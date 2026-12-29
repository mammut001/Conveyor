"""Agent list and library mixin for WebControl."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from conveyor.core.transcript_store import get_transcript_store


class AgentViewsMixin:
    """Agent list, preview, and library methods mixed into WebControl."""

    def _readable_message(self, session_id: str) -> dict[str, Any] | None:
        """Newest message worth a preview line: not a failure, notice or status line."""
        try:
            recent = get_transcript_store(self.settings).recent_messages(session_id, limit=30)
        except Exception:
            return None
        for row in reversed(recent):
            if not _hidden_from_preview(row):
                return row
        return None

    def _agent_view(self, agent: dict[str, Any], sessions: dict[str, dict[str, Any]], waiting: set[str]) -> dict[str, Any]:
        """An agent plus what its row in the list shows: preview and status."""
        from conveyor.core.redaction import redact_text

        session_id = agent["session_id"]
        session = sessions.get(session_id) or {}
        last = self._agent_last_message(agent) or get_transcript_store(self.settings).last_message(session_id)
        # A failed run or a notice is not a preview line: the row shows a red dot for a failure
        # and keeps the newest real exchange as its text.
        last_failed = bool(last) and _is_failure_row(last)
        newest = last
        if last and _hidden_from_preview(last):
            last = self._readable_message(str(last.get("session_id") or session_id))
        latest_job = session.get("latest_job") or {}
        if session_id in waiting:
            status = "waiting"
        elif latest_job.get("state") in ("running", "queued"):
            status = "working"
        else:
            status = "idle"
        preview = " ".join(redact_text(str((last or {}).get("content") or "")).split())[:160]
        # Jobs only run in a project folder that is the root of a git repository.
        workspace_status = ""
        if agent.get("workspace_path"):
            folder = Path(agent["workspace_path"])
            workspace_status = "ok" if (folder / ".git").exists() else ("not_git" if folder.is_dir() else "missing")
        return {
            **agent,
            "workspace_status": workspace_status,
            "status": status,
            "last_message": preview,
            "last_message_role": (last or {}).get("role"),
            "last_failed": last_failed,
            "last_activity": (newest or {}).get("created_at") or session.get("last_activity"),
            "message_count": session.get("message_count") or 0,
        }

    def list_agents(self) -> dict[str, Any]:
        from conveyor.agents import agents

        with agents.lookup_cache():
            if not agents.enabled(self.settings):
                return {"enabled": False, "agents": []}
            # Agent rows read latest_job, message_count and last_activity only.
            sessions = {str(item.get("id")): item for item in self.list_sessions(200, with_refinements=False)}
            waiting = {str(item.get("session_id") or "") for item in self.list_approvals()}
            return {
                "enabled": True,
                "agents": [
                    self._agent_view(agent, sessions, waiting)
                    for agent in agents.AgentStore(self.settings).list()
                ],
            }

    def save_agent(self, agent_id: str | None, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Create (agent_id None) or update an agent; None when it does not exist."""
        from conveyor.agents import agents

        store = agents.AgentStore(self.settings)
        agent = store.create(payload) if agent_id is None else store.update(agent_id, payload)
        return self._agent_view(agent, {}, set()) if agent else None

    def archive_agent(self, agent_id: str) -> bool:
        from conveyor.agents import agents

        return agents.AgentStore(self.settings).archive(agent_id)

    def _agent_screenshot_node(self, agent: dict[str, Any]) -> str:
        """Node name recorded on screenshots taken on this agent's desktop."""
        from conveyor.agents import agents
        from conveyor.desktop.desktop_computer_requests import x11_node_id

        if agent.get("display") is not None and agents.desktops_enabled(self.settings):
            return x11_node_id(agents.takeover_scope(agent["id"]))
        return str(getattr(self.settings, "conveyor_desktop_node_id", "") or "")

    def _agent_screenshots(self, agent: dict[str, Any], limit: int = 12) -> list[dict[str, Any]]:
        from conveyor.desktop.desktop_screenshot import resolve_screenshot_dir

        node = self._agent_screenshot_node(agent)
        root = resolve_screenshot_dir(self.settings)
        if not node or not root.is_dir():
            return []
        found: list[dict[str, Any]] = []
        metas = sorted(root.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)[:400]
        for meta in metas:
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("node_id") != node or not meta.with_suffix(".png").is_file():
                continue
            found.append({
                "id": meta.stem, "created_at": data.get("created_at"),
                "width": data.get("width"), "height": data.get("height"),
            })
            if len(found) >= limit:
                break
        return found

    def agent_screenshot_path(self, agent_id: str, screenshot_id: str) -> Path | None:
        """PNG of one screenshot, only if it was taken on that agent's desktop."""
        from conveyor.agents import agents
        from conveyor.desktop.desktop_screenshot import resolve_screenshot_dir

        if not agents.enabled(self.settings) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}", screenshot_id or ""):
            return None
        agent = agents.AgentStore(self.settings).get(agent_id)
        if agent is None or agent["archived"]:
            return None
        root = resolve_screenshot_dir(self.settings).resolve()
        png = (root / f"{screenshot_id}.png").resolve()
        meta = png.with_suffix(".json")
        if root not in png.parents or not png.is_file() or not meta.is_file():
            return None
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        node = self._agent_screenshot_node(agent)
        return png if node and isinstance(data, dict) and data.get("node_id") == node else None

    def agent_library(self, agent_id: str) -> dict[str, Any] | None:
        """What an agent has accumulated: files it changed, its checks, memory, screenshots."""
        from conveyor.agents import agents

        if not agents.enabled(self.settings):
            return None
        agent = agents.AgentStore(self.settings).get(agent_id)
        if agent is None or agent["archived"]:
            return None
        session = self.get_session(agent["session_id"]) or {}
        jobs = [
            {
                "id": job.get("id"), "state": job.get("state"),
                "prompt_preview": job.get("prompt_preview"), "updated_at": job.get("updated_at"),
                "changed_files": job.get("changed_files"),
            }
            for job in (session.get("jobs") or [])[:30] if job.get("changed_files")
        ]
        routine_items: list[dict[str, Any]] = []
        if getattr(self.settings, "routines_enabled", False):
            from conveyor.automation import routines
            routine_items = [
                {key: item.get(key) for key in ("id", "name", "schedule", "enabled", "next_run_at", "last_run_at")}
                for item in routines.list_routines(self.settings)
                if item.get("agent_id") == agent_id
            ]
        memory = None
        if getattr(self.settings, "long_term_memory_enabled", False) or getattr(self.settings, "memory_v2_enabled", False):
            from personal_tools import long_term_memory as ltm
            if getattr(self.settings, "memory_v2_enabled", False):
                from personal_tools import memory_v2 as ltm
            owner = ltm.WEB_OPERATOR if agent["is_default"] else ltm.agent_owner(agent_id)
            rows = ltm.list_facts(self.settings, owner)
            memory = {
                "profile": sum(1 for row in rows if row["kind"] == "profile"),
                "log": sum(1 for row in rows if row["kind"] == "log"),
            }
        return {
            "agent_id": agent_id, "jobs": jobs, "routines": routine_items, "memory": memory,
            "screenshots": self._agent_screenshots(agent),
        }


def _is_failure_row(row: dict[str, Any]) -> bool:
    from conveyor.web.web_chat import is_failure_text

    if row.get("role") != "assistant":
        return False
    return row.get("kind") == "error" or is_failure_text(str(row.get("content") or ""))


def _hidden_from_preview(row: dict[str, Any]) -> bool:
    return row.get("kind") in ("notice", "status", "change_card", "delegation_card") or _is_failure_row(row)
