"""Session view mixin for WebControl."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from conveyor.core.transcript_store import get_transcript_store, parse_stored_time, session_identity
from conveyor.core.refinement_store import RefinementStore


class SessionViewsMixin:
    """Session list, detail, and identity methods mixed into WebControl."""

    @staticmethod
    def _session_key(item: dict[str, Any], *, source_key: str = "source_chat_id") -> str | None:
        channel = str(item.get("channel") or "")
        operator = str(item.get("operator_id") or "")
        chat = str(item.get(source_key) or "")
        if not channel or not operator or not chat:
            return None
        return session_identity(channel, chat, operator)

    def _refinement_key(self, item: dict[str, Any]) -> str | None:
        physical = self._session_key(item)
        if not physical:
            return None
        from channel.types import InboundMessage
        from conveyor.agents.agent_conversations import refinement_id
        return refinement_id(self.settings, InboundMessage(
            channel=str(item["channel"]), operator_id=str(item["operator_id"]),
            chat_id=str(item["source_chat_id"]), message_id=None, text="",
        ))

    @staticmethod
    def _run_view(job: dict[str, Any]) -> dict[str, Any]:
        """Stable run navigation payload, without logs, paths or raw prompts."""
        metadata = job.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        return {
            "id": job["id"],
            "state": job.get("state"),
            "mode": job.get("mode"),
            "created_at": job.get("created_at"),
            "updated_at": job.get("updated_at"),
            "finished_at": job.get("finished_at"),
            "prompt_preview": job.get("prompt_preview"),
            "refinement_intent": bool(job.get("refinement_intent")),
            "refinement_turn": metadata.get("refinement_turn"),
        }

    def _attach_session_workbench(self, session: dict[str, Any], jobs: list[dict[str, Any]]) -> dict[str, Any]:
        """Session-native state remains correct while older runs are selected."""
        key = self._refinement_key(session)
        session["active_refinement"] = RefinementStore(self.settings).session_summary(key) if key else None
        session["runs"] = [self._run_view(item) for item in jobs]
        session["latest_job"] = jobs[0] if jobs else None
        return session

    @staticmethod
    def _identity_of(session: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(session.get("channel") or ""),
            str(session.get("operator_id") or ""),
            str(session.get("source_chat_id") or ""),
        )

    @staticmethod
    def _activity_key(session: dict[str, Any]) -> float:
        raw = str(session.get("last_activity") or "")
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0

    def _grouped_job_sessions(self, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Sessions reconstructed from queue jobs (task runs, legacy chats)."""
        grouped: dict[str, dict[str, Any]] = {}
        for job in jobs:
            chat_id = str(job.get("chat_id") or "")
            session_id = self._session_key(job, source_key="chat_id")
            if not session_id:
                continue
            session = grouped.setdefault(session_id, {
                "id": session_id,
                "channel": job.get("channel"),
                "operator_id": job.get("operator_id"),
                "source_chat_id": chat_id,
                "created_at": job.get("created_at"),
                "last_activity": job.get("updated_at") or job.get("created_at"),
                "job_count": 0,
                "message_count": 0,
                "latest_job": None,
                "title": job.get("prompt_preview") or "Session",
            })
            session["job_count"] += 1
            if session["latest_job"] is None:
                session["latest_job"] = job
        return list(grouped.values())

    def list_sessions(self, limit: int = 50, *, with_refinements: bool = True) -> list[dict[str, Any]]:
        store = get_transcript_store(self.settings)
        transcript_sessions = store.list_sessions(limit)
        # Callers that skip refinements read state, counts, and activity only.
        jobs = self.queue.list_jobs(500, brief=not with_refinements)
        if transcript_sessions:
            latest_by_session: dict[tuple[str, str, str], dict[str, Any]] = {}
            for job in jobs:
                key = (
                    str(job.get("channel") or ""),
                    str(job.get("operator_id") or ""),
                    str(job.get("chat_id") or ""),
                )
                if all(key) and key not in latest_by_session:
                    latest_by_session[key] = job
            for session in transcript_sessions:
                session["last_activity"] = session.get("updated_at") or session.get("created_at")
                key = (
                    str(session.get("channel") or ""),
                    str(session.get("operator_id") or ""),
                    str(session.get("source_chat_id") or ""),
                )
                session["latest_job"] = latest_by_session.get(key)

        # Job-only sessions (task runs whose transcript was never written, or
        # installs without a transcript yet) are listed too. A session that has
        # both a transcript row and jobs is already in the list, once. A
        # conversation the owner archived or deleted must not come back this
        # way: its jobs still show in the job list, but not as a session.
        known_ids = {str(session.get("id") or "") for session in transcript_sessions}
        known_identities = {self._identity_of(session) for session in transcript_sessions}
        hidden_ids, hidden_identities = store.hidden_sessions()

        def hidden_after(session: dict[str, Any]) -> bool:
            """True when the conversation was hidden at or after its newest job.

            The transcript is written when a job ends, so a /run queued after
            the archive or delete is only visible through the queue. Such a job
            is newer than the hide and keeps the session listed.
            """
            for table, key in ((hidden_ids, session["id"]), (hidden_identities, self._identity_of(session))):
                if key not in table:
                    continue
                hidden_at = table[key]
                if hidden_at is None:
                    return True
                newest = parse_stored_time(session.get("created_at"))
                return newest is None or newest <= hidden_at
            return False

        job_only = [
            session for session in self._grouped_job_sessions(jobs)
            if session["id"] not in known_ids
            and self._identity_of(session) not in known_identities
            and not hidden_after(session)
        ]
        # Callers that never read active_refinement (list_agents) skip this.
        # Only chats with an active chain need a key: resolving every row
        # queries agent conversations and can insert a conversation root.
        if with_refinements and (transcript_sessions or job_only):
            from conveyor.agents.agents import lookup_cache
            store = RefinementStore(self.settings)
            active_bases: set[str] = set()
            for session_id in store.active_session_ids():
                active_bases.add(session_id)
                active_bases.add(session_id.rsplit(":conversation:", 1)[0])
            with lookup_cache():
                ref_keys = {
                    id(session): self._refinement_key_when_active(session, active_bases)
                    for session in transcript_sessions
                }
                job_keys = {
                    id(session): self._refinement_key_when_active(session, active_bases)
                    for session in job_only
                }
            summaries = store.active_summaries([
                key for key in (*ref_keys.values(), *job_keys.values()) if key
            ])
            for session in transcript_sessions:
                session["active_refinement"] = summaries.get(ref_keys.get(id(session)) or "")
            for session in job_only:
                session["active_refinement"] = summaries.get(job_keys.get(id(session)) or "")
        rows = [*transcript_sessions, *job_only]
        rows.sort(key=self._activity_key, reverse=True)
        return rows[:limit]

    def get_session(self, session_id: str, *, message_limit: int | None = None) -> dict[str, Any] | None:
        transcript = get_transcript_store(self.settings).get_session(session_id, message_limit=message_limit)
        if transcript is not None:
            source_chat_id = str(transcript.get("source_chat_id") or "")
            jobs = self.list_jobs(
                200, session_id=source_chat_id,
                channel=str(transcript.get("channel") or ""),
                operator_id=str(transcript.get("operator_id") or ""),
            )
            transcript["last_activity"] = transcript.get("updated_at") or transcript.get("created_at")
            transcript["jobs"] = jobs
            transcript["job_count"] = len(jobs)
            return self._attach_session_workbench(transcript, jobs)
        # Legacy transcript-less sessions are only safe to reconstruct when
        # their chat ID belongs to a single channel/operator scope. A raw chat
        # ID can collide across Telegram, Feishu and Web.
        # The stable ID is the only cross-channel-safe lookup. A legacy raw
        # chat ID is accepted only when the queue has one unambiguous identity.
        recent = self.list_jobs(500)
        jobs = [
            job for job in recent
            if self._session_key(job, source_key="chat_id") == session_id
        ][:200]
        if not jobs:
            legacy = [job for job in recent if job.get("chat_id") == session_id]
            identities = {self._session_key(item, source_key="chat_id") for item in legacy}
            if len(identities) != 1 or None in identities:
                empty = self._empty_agent_session(session_id) if not legacy else None
                return self._attach_session_workbench(empty, []) if empty else None
            jobs = legacy[:200]
        session = {
            "id": session_id,
            "channel": jobs[0].get("channel"),
            "operator_id": jobs[0].get("operator_id"),
            "source_chat_id": jobs[0].get("chat_id"),
            "created_at": jobs[-1].get("created_at"),
            "last_activity": jobs[0].get("updated_at") or jobs[0].get("created_at"),
            "jobs": jobs,
            "messages": [],
            "job_count": len(jobs),
        }
        return self._attach_session_workbench(session, jobs)

    def _empty_agent_session(self, session_id: str) -> dict[str, Any] | None:
        """An agent's conversation exists from the moment the agent does."""
        from conveyor.agents import agents

        if not agents.enabled(self.settings):
            return None
        for agent in agents.AgentStore(self.settings).list():
            if agent["session_id"] == session_id:
                return {
                    "id": session_id, "channel": agents.WEB_CHANNEL, "operator_id": agents.WEB_OPERATOR,
                    "source_chat_id": agents.chat_id_for(agent["id"]), "title": agent["name"],
                    "created_at": None, "last_activity": None,
                    "jobs": [], "messages": [], "job_count": 0, "message_count": 0,
                }
        return None

    def resolve_session_identity(self, session_id: str) -> tuple[str, str, str] | None:
        transcript = get_transcript_store(self.settings).get_session(session_id)
        if transcript is None:
            return None
        channel = str(transcript.get("channel") or "")
        operator_id = str(transcript.get("operator_id") or "")
        source_chat_id = str(transcript.get("source_chat_id") or "")
        if channel not in ("telegram", "feishu", "web") or not operator_id or not source_chat_id:
            return None
        return channel, operator_id, source_chat_id

    def archive_session(self, session_id: str) -> bool:
        store = get_transcript_store(self.settings)
        return store.archive_session(session_id) or self._hide_job_only(session_id, archive=True)

    def delete_session(self, session_id: str) -> bool:
        store = get_transcript_store(self.settings)
        return store.delete_session(session_id) or self._hide_job_only(session_id, archive=False)

    def _hide_job_only(self, session_id: str, *, archive: bool) -> bool:
        """Hide a job-only conversation that a newer job brought back into the list."""
        for session in self.list_sessions(limit=200, with_refinements=False):
            if session["id"] != session_id:
                continue
            return get_transcript_store(self.settings).hide_job_only_session(
                session_id,
                channel=str(session.get("channel") or ""),
                operator_id=str(session.get("operator_id") or ""),
                source_chat_id=str(session.get("source_chat_id") or ""),
                archive=archive,
            )
        return False
