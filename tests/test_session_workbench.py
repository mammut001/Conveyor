"""Session-native refinement and run history, including channel isolation."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from handlers.job_queue import JobQueue
from conveyor.core.refinement_store import RefinementStore
from conveyor.core.transcript_store import get_transcript_store, session_identity
from conveyor.web.web_control import WebControl


class SessionWorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.settings = SimpleNamespace(
            codex_memory_root=root,
            codex_task_root=root / "tasks",
            conveyor_max_pending_jobs=10,
            conveyor_event_retention_per_job=100,
        )
        self.queue = JobQueue()
        self.runner = SimpleNamespace(current_job=None)
        self.queue.configure(self.settings, self.runner, recover=False)
        self.control = WebControl(self.settings, self.runner, self.queue)
        self.store = RefinementStore(self.settings)
        self.web_session = session_identity("web", "same", "alice")
        self.telegram_session = session_identity("telegram", "same", "alice")
        for channel, key in (("web", self.web_session), ("telegram", self.telegram_session)):
            get_transcript_store(self.settings).append_turn(
                key, "fix the UI", "done", channel=channel,
                operator_id="alice", source_chat_id="same",
            )

    def insert_job(self, job_id, channel, *, state="completed", turn=None):
        now = datetime.now(timezone.utc).isoformat()
        key = session_identity(channel, "same", "alice")
        metadata = {"refinement_turn": turn} if turn else {}
        conn = self.queue._get_conn()
        try:
            with conn:
                conn.execute(
                    """INSERT INTO queued_jobs
                       (id, operator_id, channel, chat_id, mode, prompt, state,
                        created_at, updated_at, position, metadata_json, session_id)
                       VALUES (?, 'alice', ?, 'same', 'run', ?, ?, ?, ?, 0, ?, ?)""",
                    (job_id, channel, "same prompt " + job_id, state, now, now,
                     json.dumps(metadata), key),
                )
        finally:
            conn.close()

    def make_active(self):
        return self.store.bind_new(
            session_id=self.web_session, channel="web", operator_id="alice",
            source_chat_id="same", worktree_path=Path(self.temp.name) / "private" / "wt",
            runtime_job_id="runtime-w1", queue_job_id="web-1",
        )

    def test_active_chain_is_authoritative_and_scoped(self):
        self.insert_job("web-1", "web", turn=1)
        self.insert_job("tg-1", "telegram")
        active = self.make_active()
        sessions = {item["id"]: item for item in self.control.list_sessions()}
        self.assertEqual(sessions[self.web_session]["active_refinement"]["chain_id"], active["id"])
        self.assertEqual(sessions[self.web_session]["active_refinement"]["turn_count"], 1)
        self.assertEqual(sessions[self.web_session]["latest_job"]["id"], "web-1")
        self.assertEqual(sessions[self.telegram_session]["latest_job"]["id"], "tg-1")
        self.assertIsNone(sessions[self.telegram_session]["active_refinement"])
        # The server never sends paths (or the owner runtime's log contents).
        self.assertNotIn(str(Path(self.temp.name)), json.dumps(sessions))
        self.assertNotIn("worktree_path", json.dumps(sessions))

    def test_historical_runs_and_state_survive_switch_and_close(self):
        self.insert_job("web-1", "web", turn=1)
        self.insert_job("web-2", "web", turn=2)
        self.insert_job("tg-1", "telegram")
        active = self.make_active()
        self.store.continue_active(
            session_id=self.web_session, chain_id=active["id"],
            expected_worktree_path=active["worktree_path"],
            runtime_job_id="runtime-w2", queue_job_id="web-2",
        )
        detail = self.control.get_session(self.web_session)
        self.assertEqual({run["id"] for run in detail["runs"]}, {"web-1", "web-2"})
        self.assertTrue(all(run["id"].startswith("web-") for run in detail["runs"]))
        self.assertEqual(detail["active_refinement"]["turn_count"], 2)
        self.assertEqual(detail["active_refinement"]["latest_queue_job_id"], "web-2")
        self.assertNotIn("worktree_path", json.dumps(detail["active_refinement"]))
        self.store.close_active_for_worktree(active["worktree_path"], state="applied", reason="approved")
        detail = self.control.get_session(self.web_session)
        self.assertIsNone(detail["active_refinement"])
        self.assertEqual(len(detail["runs"]), 2)

    def test_legacy_ambiguous_chat_id_refused(self):
        self.insert_job("web-1", "web")
        self.insert_job("tg-1", "telegram")
        # Two channels share a raw chat ID. An un-namespaced legacy fallback
        # must never combine those jobs in one response.
        self.assertIsNone(self.control.get_session("same"))

    def test_many_colliding_channel_jobs_cannot_hide_own_runs(self):
        self.insert_job("web-1", "web")
        for index in range(220):
            self.insert_job(f"tg-{index:03d}", "telegram")
        detail = self.control.get_session(self.web_session)
        self.assertEqual([run["id"] for run in detail["runs"]], ["web-1"])
        self.assertEqual([job["id"] for job in detail["jobs"]], ["web-1"])

    def test_batch_summaries_do_not_leak_other_sessions(self):
        active = self.make_active()
        self.assertEqual(self.store.active_summaries([]), {})
        grouped = self.store.active_summaries([
            self.web_session, self.telegram_session, self.web_session, "not-found",
        ])
        self.assertEqual(list(grouped), [self.web_session])
        self.assertEqual(grouped[self.web_session]["chain_id"], active["id"])
        self.assertNotIn("worktree_path", grouped[self.web_session])

    def insert_job_in(self, job_id, channel, chat_id, updated_at):
        """A finished task run whose session has no transcript row yet."""
        conn = self.queue._get_conn()
        try:
            with conn:
                conn.execute(
                    """INSERT INTO queued_jobs
                       (id, operator_id, channel, chat_id, mode, prompt, state,
                        created_at, updated_at, position, metadata_json, session_id)
                       VALUES (?, 'alice', ?, ?, 'fix', ?, 'completed', ?, ?, 0, '{}', ?)""",
                    (job_id, channel, chat_id, "task " + job_id, updated_at, updated_at,
                     session_identity(channel, chat_id, "alice")),
                )
        finally:
            conn.close()

    def test_job_only_sessions_join_transcript_sessions_once_newest_first(self):
        task_session = session_identity("web", "task-only", "alice")
        self.insert_job_in("task-1", "web", "task-only", "2099-01-01T00:00:00+00:00")
        # Same identity as a transcript session: must not be listed twice.
        self.insert_job("web-1", "web", turn=1)
        sessions = self.control.list_sessions()
        ids = [item["id"] for item in sessions]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids.count(self.web_session), 1)
        self.assertIn(self.telegram_session, ids)
        self.assertEqual(ids[0], task_session)
        self.assertEqual(sessions[0]["latest_job"]["id"], "task-1")
        self.assertEqual(sessions[0]["job_count"], 1)

    def test_task_run_request_and_reply_are_kept_in_its_session(self):
        from conveyor.entrypoints.web_console import WebOutbound
        task_session = session_identity("web", "task-only", "alice")
        self.insert_job_in("task-2", "web", "task-only", "2099-01-02T00:00:00+00:00")
        port = WebOutbound(self.settings, task_session, is_codex=True, prompt="改代码：加一行说明")
        msg = SimpleNamespace(channel="web", operator_id="alice", chat_id="task-only")
        port.record_task_turn(msg, "task-2", "改代码：加一行说明", "已在 README 末尾加了一行说明。")

        detail = self.control.get_session(task_session)
        self.assertEqual([m["role"] for m in detail["messages"]], ["user", "assistant"])
        self.assertEqual([m["job_id"] for m in detail["messages"]], ["task-2", "task-2"])
        self.assertEqual(detail["messages"][0]["content"], "改代码：加一行说明")
        self.assertEqual(detail["messages"][1]["content"], "已在 README 末尾加了一行说明。")
        # The session now comes from its transcript row and is still listed once.
        ids = [item["id"] for item in self.control.list_sessions()]
        self.assertEqual(ids.count(task_session), 1)

    def test_active_session_ids_lists_only_open_chains(self):
        self.assertEqual(self.store.active_session_ids(), set())
        self.make_active()
        closed = self.store.bind_new(
            session_id=self.telegram_session, channel="telegram", operator_id="alice",
            source_chat_id="same", worktree_path=Path(self.temp.name) / "private" / "tg",
            runtime_job_id="runtime-tg", queue_job_id="tg-1",
        )
        self.store.mark_stale(closed["id"], "closed")
        self.assertEqual(self.store.active_session_ids(), {self.web_session})

    def test_list_sessions_resolves_refinement_keys_only_for_active_chains(self):
        store = get_transcript_store(self.settings)
        idle = session_identity("web", "idle", "alice")
        wildcard = session_identity("web", "100%", "alice")
        exact = session_identity("web", "1000", "alice")
        for key, chat in ((idle, "idle"), (wildcard, "100%"), (exact, "1000")):
            store.append_turn(
                key, "hi", "ok", channel="web", operator_id="alice", source_chat_id=chat,
            )
        store.ensure_session("bare-session")
        scoped = self.web_session + ":conversation:cid1"
        scoped_chain = self.store.bind_new(
            session_id=scoped, channel="web", operator_id="alice", source_chat_id="same",
            worktree_path=Path(self.temp.name) / "private" / "scoped",
            runtime_job_id="runtime-scoped", queue_job_id="web-scoped",
        )
        exact_chain = self.store.bind_new(
            session_id=exact, channel="web", operator_id="alice", source_chat_id="1000",
            worktree_path=Path(self.temp.name) / "private" / "exact",
            runtime_job_id="runtime-exact", queue_job_id="web-exact",
        )
        stale = self.store.bind_new(
            session_id=idle, channel="web", operator_id="alice", source_chat_id="idle",
            worktree_path=Path(self.temp.name) / "private" / "idle",
            runtime_job_id="runtime-idle", queue_job_id="web-idle",
        )
        self.store.mark_stale(stale["id"], "closed")
        calls = []
        original = self.control._refinement_key

        def wrapped(session):
            calls.append((session.get("channel"), session.get("source_chat_id"), session.get("id")))
            if session.get("channel") == "web" and session.get("source_chat_id") == "same":
                return scoped
            return original(session)

        self.control._refinement_key = wrapped
        try:
            sessions = {item["id"]: item for item in self.control.list_sessions()}
        finally:
            del self.control._refinement_key
        # "100%" must not match the "1000" chain the way a SQL LIKE would.
        self.assertEqual(
            {(channel, chat) for channel, chat, _session_id in calls},
            {("web", "same"), ("web", "1000")},
        )
        self.assertEqual(sessions[self.web_session]["active_refinement"]["chain_id"], scoped_chain["id"])
        self.assertEqual(sessions[exact]["active_refinement"]["chain_id"], exact_chain["id"])
        for key in (self.telegram_session, idle, wildcard, "bare-session"):
            self.assertIn("active_refinement", sessions[key])
            self.assertIsNone(sessions[key]["active_refinement"])

    def test_job_only_refinement_key_is_resolved_once_inside_lookup_cache(self):
        from contextlib import contextmanager
        from unittest import mock
        from conveyor.agents import agents as agents_mod

        self.insert_job_in("task-9", "web", "task-only", "2099-01-01T00:00:00+00:00")
        task = session_identity("web", "task-only", "alice")
        active = self.store.bind_new(
            session_id=task, channel="web", operator_id="alice", source_chat_id="task-only",
            worktree_path=Path(self.temp.name) / "private" / "task",
            runtime_job_id="runtime-task", queue_job_id="task-9",
        )
        state = {"inside": False}
        real_cache = agents_mod.lookup_cache

        @contextmanager
        def spy():
            with real_cache():
                state["inside"] = True
                try:
                    yield
                finally:
                    state["inside"] = False

        calls = []
        original = self.control._refinement_key

        def wrapped(session):
            calls.append(state["inside"])
            return original(session)

        self.control._refinement_key = wrapped
        try:
            with mock.patch.object(agents_mod, "lookup_cache", spy):
                sessions = {item["id"]: item for item in self.control.list_sessions()}
        finally:
            del self.control._refinement_key
        self.assertEqual(calls, [True])
        self.assertEqual(sessions[task]["active_refinement"]["chain_id"], active["id"])
        self.assertIsNone(sessions[self.web_session]["active_refinement"])
        self.assertIn("active_refinement", sessions[self.telegram_session])
        self.assertIsNone(sessions[self.telegram_session]["active_refinement"])


if __name__ == "__main__":
    unittest.main()
