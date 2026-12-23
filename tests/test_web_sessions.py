from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from handlers.job_queue import JobQueue
from conveyor.core.transcript_store import get_transcript_store, session_identity
from conveyor.web.web_control import WebControl


class WebSessionTests(unittest.TestCase):
    def test_namespaced_transcript_maps_to_source_queue_identity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = SimpleNamespace(
                codex_memory_root=root,
                codex_task_root=root / "tasks",
                conveyor_max_pending_jobs=10,
                conveyor_event_retention_per_job=100,
            )
            runner = SimpleNamespace(current_job=None)
            queue = JobQueue()
            queue.configure(settings, runner, recover=False)
            self.assertEqual(
                queue._db_path(),
                root / "state" / "job_queue.sqlite3",
            )
            now = datetime.now(timezone.utc).isoformat()
            connection = queue._get_conn()
            try:
                with connection:
                    connection.execute(
                        """INSERT INTO queued_jobs
                           (id, operator_id, channel, chat_id, mode, prompt, state,
                            created_at, updated_at, position, metadata_json)
                           VALUES ('q1', 'operator', 'telegram', 'same', 'run', 'hello',
                                   'completed', ?, ?, 0, '{}')""",
                        (now, now),
                    )
            finally:
                connection.close()

            durable_id = session_identity("telegram", "same", "operator")
            get_transcript_store(settings).append_turn(
                durable_id, "hello", "world", channel="telegram",
                operator_id="operator", source_chat_id="same",
            )
            control = WebControl(settings, runner, queue)

            sessions = control.list_sessions()
            self.assertEqual(sessions[0]["id"], durable_id)
            self.assertEqual(sessions[0]["latest_job"]["id"], "q1")
            detail = control.get_session(durable_id)
            self.assertEqual([job["id"] for job in detail["jobs"]], ["q1"])
            self.assertEqual(
                control.resolve_session_identity(durable_id),
                ("telegram", "operator", "same"),
            )

    def test_brief_list_skips_preview_and_session_list_uses_it_without_refinements(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = SimpleNamespace(
                codex_memory_root=root,
                codex_task_root=root / "tasks",
                conveyor_max_pending_jobs=10,
                conveyor_event_retention_per_job=100,
            )
            runner = SimpleNamespace(current_job=None)
            queue = JobQueue()
            queue.configure(settings, runner, recover=False)
            now = datetime.now(timezone.utc).isoformat()
            connection = queue._get_conn()
            try:
                with connection:
                    connection.execute(
                        """INSERT INTO queued_jobs
                           (id, operator_id, channel, chat_id, mode, prompt, state,
                            created_at, updated_at, position, metadata_json)
                           VALUES ('q1', 'operator', 'telegram', 'same', 'run', 'hello',
                                   'completed', ?, ?, 0, '{"turn": 1}')""",
                        (now, now),
                    )
                    connection.execute(
                        """INSERT INTO queued_jobs
                           (id, operator_id, channel, chat_id, mode, prompt, state,
                            created_at, updated_at, position, metadata_json)
                           VALUES ('q2', 'operator', 'telegram', 'other', 'run', 'secret prompt',
                                   'running', ?, ?, 0, '{"turn": 2}')""",
                        (now, now),
                    )
            finally:
                connection.close()

            columns = {"id", "state", "channel", "operator_id", "chat_id", "created_at", "updated_at"}
            with patch("handlers.queueing.views._prompt_preview") as preview, \
                 patch("handlers.queueing.views.json.loads") as loads:
                brief = {item["id"]: item for item in queue.list_jobs(10, brief=True)}
            self.assertFalse(preview.called)
            self.assertFalse(loads.called)
            self.assertEqual(set(brief), {"q1", "q2"})
            scoped = queue.list_jobs(10, session_id="other", brief=True)
            self.assertEqual([item["id"] for item in scoped], ["q2"])
            full = {item["id"]: item for item in queue.list_jobs(10)}
            for job_id, row in brief.items():
                self.assertEqual(set(row), columns)
                for key in columns:
                    self.assertEqual(row[key], full[job_id][key])
                self.assertIn("prompt_preview", full[job_id])
                self.assertIn("metadata", full[job_id])

            durable_id = session_identity("telegram", "same", "operator")
            get_transcript_store(settings).append_turn(
                durable_id, "hello", "world", channel="telegram",
                operator_id="operator", source_chat_id="same",
            )
            control = WebControl(settings, runner, queue)
            slim = {item["id"]: item for item in control.list_sessions(with_refinements=False)}
            main = slim[durable_id]
            self.assertEqual(main["latest_job"]["state"], "completed")
            self.assertNotIn("prompt_preview", main["latest_job"])
            self.assertNotIn("metadata", main["latest_job"])
            self.assertEqual(main["message_count"], 2)
            self.assertTrue(main["last_activity"])
            job_only_id = session_identity("telegram", "other", "operator")
            self.assertEqual(slim[job_only_id]["title"], "Session")
            self.assertEqual(slim[job_only_id]["latest_job"]["state"], "running")

            wide = {item["id"]: item for item in control.list_sessions()}
            self.assertEqual(wide[durable_id]["latest_job"]["prompt_preview"], "hello")
            self.assertEqual(wide[durable_id]["latest_job"]["metadata"], {"turn": 1})
            self.assertEqual(wide[job_only_id]["title"], "secret prompt")

    def test_archived_or_deleted_conversation_does_not_return_as_job_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = SimpleNamespace(
                codex_memory_root=root,
                codex_task_root=root / "tasks",
                conveyor_max_pending_jobs=10,
                conveyor_event_retention_per_job=100,
            )
            runner = SimpleNamespace(current_job=None)
            queue = JobQueue()
            queue.configure(settings, runner, recover=False)
            now = datetime.now(timezone.utc).isoformat()
            connection = queue._get_conn()
            try:
                with connection:
                    for job_id, chat_id in (("q1", "archived-chat"), ("q2", "deleted-chat")):
                        connection.execute(
                            """INSERT INTO queued_jobs
                               (id, operator_id, channel, chat_id, mode, prompt, state,
                                created_at, updated_at, position, metadata_json)
                               VALUES (?, 'operator', 'web', ?, 'run', 'prompt', 'completed', ?, ?, 0, '{}')""",
                            (job_id, chat_id, now, now),
                        )
            finally:
                connection.close()

            store = get_transcript_store(settings)
            archived_id = session_identity("web", "archived-chat", "operator")
            deleted_id = session_identity("web", "deleted-chat", "operator")
            for session_id, chat_id in ((archived_id, "archived-chat"), (deleted_id, "deleted-chat")):
                store.append_turn(
                    session_id, "hello", "world", channel="web",
                    operator_id="operator", source_chat_id=chat_id,
                )
            control = WebControl(settings, runner, queue)
            self.assertIn(archived_id, [item["id"] for item in control.list_sessions()])

            self.assertTrue(control.archive_session(archived_id))
            self.assertTrue(control.delete_session(deleted_id))
            sessions = {item["id"]: item for item in control.list_sessions()}
            self.assertNotIn(archived_id, sessions)
            self.assertNotIn(deleted_id, sessions)
            # Their jobs stay in the job list.
            self.assertEqual({job["id"] for job in control.list_jobs(10)}, {"q1", "q2"})
            # Deleting an already deleted conversation stays a no-op, not a comeback.
            self.assertFalse(control.delete_session(deleted_id))
            self.assertEqual({item["id"] for item in control.list_sessions()}, set())

    def test_new_job_after_archiving_reveals_the_conversation_again(self):
        # A chat has one stable session id, and its transcript is only written
        # when a job ends. Archiving in the sidebar must not hide the /run the
        # owner sends next while it is queued or running.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = SimpleNamespace(
                codex_memory_root=root,
                codex_task_root=root / "tasks",
                conveyor_max_pending_jobs=10,
                conveyor_event_retention_per_job=100,
            )
            runner = SimpleNamespace(current_job=None)
            queue = JobQueue()
            queue.configure(settings, runner, recover=False)
            store = get_transcript_store(settings)
            session_id = session_identity("telegram", "42", "operator")
            store.append_turn(
                session_id, "hello", "world", channel="telegram",
                operator_id="operator", source_chat_id="42",
            )
            control = WebControl(settings, runner, queue)
            self.assertTrue(control.archive_session(session_id))
            self.assertEqual(control.list_sessions(), [])

            now = datetime.now(timezone.utc).isoformat()
            connection = queue._get_conn()
            try:
                with connection:
                    connection.execute(
                        """INSERT INTO queued_jobs
                           (id, operator_id, channel, chat_id, mode, prompt, state,
                            created_at, updated_at, position, metadata_json)
                           VALUES ('q-new', 'operator', 'telegram', '42', 'run', 'deploy now',
                                   'running', ?, ?, 0, '{}')""",
                        (now, now),
                    )
            finally:
                connection.close()

            sessions = {item["id"]: item for item in control.list_sessions()}
            self.assertIn(session_id, sessions)
            self.assertEqual(sessions[session_id]["latest_job"]["state"], "running")

            # A job older than the archive stays hidden.
            self.assertTrue(control.archive_session(session_id))
            self.assertEqual(control.list_sessions(), [])

    def test_conversation_brought_back_by_new_job_can_be_deleted_and_archived_again(self):
        # After a delete, a /run from the same chat lists the conversation from
        # the queue alone. Its transcript row is gone, so the owner must still be
        # able to hide it again.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = SimpleNamespace(
                codex_memory_root=root,
                codex_task_root=root / "tasks",
                conveyor_max_pending_jobs=10,
                conveyor_event_retention_per_job=100,
            )
            runner = SimpleNamespace(current_job=None)
            queue = JobQueue()
            queue.configure(settings, runner, recover=False)
            store = get_transcript_store(settings)
            control = WebControl(settings, runner, queue)

            def add_job(job_id, chat_id):
                now = datetime.now(timezone.utc).isoformat()
                connection = queue._get_conn()
                try:
                    with connection:
                        connection.execute(
                            """INSERT INTO queued_jobs
                               (id, operator_id, channel, chat_id, mode, prompt, state,
                                created_at, updated_at, position, metadata_json)
                               VALUES (?, 'operator', 'telegram', ?, 'run', 'deploy now',
                                       'running', ?, ?, 0, '{}')""",
                            (job_id, chat_id, now, now),
                        )
                finally:
                    connection.close()

            session_id = session_identity("telegram", "5", "operator")
            store.append_turn(
                session_id, "hello", "world", channel="telegram",
                operator_id="operator", source_chat_id="5",
            )
            self.assertTrue(control.delete_session(session_id))
            self.assertEqual(control.list_sessions(), [])

            add_job("q-new", "5")
            self.assertEqual([item["id"] for item in control.list_sessions()], [session_id])
            self.assertTrue(control.delete_session(session_id))
            self.assertEqual(control.list_sessions(), [])

            add_job("q-newer", "5")
            self.assertEqual([item["id"] for item in control.list_sessions()], [session_id])
            self.assertTrue(control.archive_session(session_id))
            self.assertEqual(control.list_sessions(), [])

    def test_deleted_supervisor_worktree_session_is_not_recreated_by_read_poll(self) -> None:
        # The worktree listing calls insert_session_if_absent on every poll. A
        # deleted conversation must stay deleted instead of coming back empty.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = SimpleNamespace(
                codex_memory_root=root,
                codex_task_root=root / "tasks",
                conveyor_max_pending_jobs=10,
                conveyor_event_retention_per_job=100,
            )
            runner = SimpleNamespace(current_job=None)
            queue = JobQueue()
            queue.configure(settings, runner, recover=False)
            store = get_transcript_store(settings)
            session_id = session_identity("web", "supwt-1", "web-console")
            store.append_turn(
                session_id, "hello", "world", channel="web",
                operator_id="web-console", source_chat_id="supwt-1",
            )
            control = WebControl(settings, runner, queue)
            self.assertTrue(control.delete_session(session_id))

            self.assertIsNone(
                store.insert_session_if_absent(
                    session_id, channel="web", operator_id="web-console",
                    source_chat_id="supwt-1", title="Code · repo (main)",
                )
            )
            self.assertIsNone(store.get_session(session_id))
            self.assertEqual(control.list_sessions(), [])
            self.assertIn(session_id, store.hidden_sessions()[0])

    def test_session_that_only_ever_had_jobs_still_shows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            settings = SimpleNamespace(
                codex_memory_root=root,
                codex_task_root=root / "tasks",
                conveyor_max_pending_jobs=10,
                conveyor_event_retention_per_job=100,
            )
            runner = SimpleNamespace(current_job=None)
            queue = JobQueue()
            queue.configure(settings, runner, recover=False)
            now = datetime.now(timezone.utc).isoformat()
            connection = queue._get_conn()
            try:
                with connection:
                    connection.execute(
                        """INSERT INTO queued_jobs
                           (id, operator_id, channel, chat_id, mode, prompt, state,
                            created_at, updated_at, position, metadata_json)
                           VALUES ('q1', 'operator', 'web', 'task-only', 'run', 'task prompt',
                                   'completed', ?, ?, 0, '{}')""",
                        (now, now),
                    )
            finally:
                connection.close()

            control = WebControl(settings, runner, queue)
            sessions = control.list_sessions()
            self.assertEqual([item["id"] for item in sessions],
                             [session_identity("web", "task-only", "operator")])
            self.assertEqual(sessions[0]["message_count"], 0)


if __name__ == "__main__":
    unittest.main()
