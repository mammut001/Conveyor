"""Pause visibility, clear events, redacted completion errors, and start times."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from channel.types import InboundMessage
from handlers.job_queue import JobQueue, QueueJobState


class NullPort:
    async def reply(self, *_args):
        return None


class QueueStateFixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = SimpleNamespace(
            codex_memory_root=self.root,
            codex_task_root=self.root / "tasks",
            conveyor_max_pending_jobs=10,
            conveyor_event_retention_per_job=100,
        )
        self.runner = SimpleNamespace(current_job=None)

    def _queue(self) -> JobQueue:
        queue = JobQueue(max_length=10)
        queue.configure(self.settings, self.runner, recover=False)
        return queue

    def _msg(self, text: str = "work") -> InboundMessage:
        return InboundMessage(
            channel="web", operator_id="op", chat_id="chat", message_id=None, text=text,
        )

    def _error_of(self, queue: JobQueue, job_id: str) -> str | None:
        conn = queue._get_conn()
        try:
            row = conn.execute("SELECT error FROM queued_jobs WHERE id = ?", (job_id,)).fetchone()
        finally:
            conn.close()
        return None if row is None else row["error"]

    def _times_of(self, queue: JobQueue, job_id: str) -> tuple[str, str, str]:
        conn = queue._get_conn()
        try:
            row = conn.execute(
                "SELECT state, started_at, finished_at FROM queued_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        finally:
            conn.close()
        return row["state"], row["started_at"], row["finished_at"]

    def _events(self, queue: JobQueue, job_id: str, kind: str) -> list[sqlite3.Row]:
        conn = sqlite3.connect(queue._db_path())
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT kind, payload_json, session_id FROM agent_events "
                "WHERE job_id = ? AND kind = ?",
                (job_id, kind),
            ).fetchall()
        finally:
            conn.close()

    def test_pause_state_follows_the_shared_database(self):
        """A second JobQueue on the same database must see pause and resume."""
        first = self._queue()
        second = self._queue()

        async def scenario():
            await first.pause()
            second._paused = False
            self.assertTrue(second.is_paused)
            second._paused = False
            status = await second.get_queue_status()
            self.assertIn("已暂停", status)
            self.assertNotIn("运行状态: 运行中", status)

            ok, _, job = await second.enqueue(
                "run", "held", self._msg(), NullPort(), self.runner,
            )
            self.assertTrue(ok)
            second._paused = False
            self.assertFalse(second.can_start(job.id))

            await second.resume()
            first._paused = True
            self.assertFalse(first.is_paused)
            first._paused = True
            status = await first.get_queue_status()
            self.assertIn("运行状态: 运行中", status)
            self.assertNotIn("已暂停", status)

            first._paused = True
            self.assertTrue(first.can_start(job.id))
            started: list[str] = []

            async def start(queued):
                started.append(queued.id)

            first.set_start_callback(start)
            first._paused = True
            await first.start_next()
            self.assertEqual(started, [job.id])
            self.assertEqual((await first.get_job(job.id)).state, QueueJobState.RUNNING)

        asyncio.run(scenario())

    def test_unreadable_pause_flag_keeps_last_known_value(self):
        queue = self._queue()
        real_get_conn = queue._get_conn

        class _PauseUnreadable:
            """Connection whose pause-flag read fails; every other statement runs."""

            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args, **kwargs):
                if isinstance(sql, str) and "key = 'paused'" in sql:
                    raise sqlite3.OperationalError("pause flag unreadable")
                return self._conn.execute(sql, *args, **kwargs)

            def close(self):
                self._conn.close()

            def __getattr__(self, name):
                return getattr(self._conn, name)

        def broken():
            return _PauseUnreadable(real_get_conn())

        async def scenario():
            ok, _, job = await queue.enqueue("run", "held", self._msg(), NullPort(), self.runner)
            self.assertTrue(ok)
            queue._paused = True
            queue._get_conn = broken
            self.assertTrue(queue.is_paused)
            self.assertFalse(queue.can_start(job.id))
            status = await queue.get_queue_status()
            self.assertIn("已暂停", status)

            queue._get_conn = real_get_conn
            conn = real_get_conn()
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO queue_metadata (key, value) VALUES ('paused', 'true')"
                    )
            finally:
                conn.close()
            queue._paused = False
            queue._get_conn = broken
            self.assertFalse(queue.is_paused)
            self.assertTrue(queue.can_start(job.id))

        asyncio.run(scenario())

    def test_clear_emits_task_cancelled_after_commit(self):
        queue = self._queue()

        async def scenario():
            ok, _, running = await queue.enqueue("run", "live", self._msg("live"), NullPort(), self.runner)
            ok_one, _, one = await queue.enqueue("run", "one", self._msg("one"), NullPort(), self.runner)
            ok_two, _, two = await queue.enqueue("run", "two", self._msg("two"), NullPort(), self.runner)
            self.assertTrue(ok and ok_one and ok_two)
            claimed = await queue.dequeue(require_idle=True)
            self.assertEqual(claimed.id, running.id)

            import conveyor.agents.agent_events as events
            original = events.emit_event
            seen: list[tuple[str, object, str]] = []

            def spy(settings, kind, job_id, payload=None, **kwargs):
                if kind == "task.cancelled":
                    check = sqlite3.connect(queue._db_path())
                    check.execute("PRAGMA busy_timeout = 200")
                    try:
                        state = check.execute(
                            "SELECT state FROM queued_jobs WHERE id = ?", (job_id,)
                        ).fetchone()[0]
                    finally:
                        check.close()
                    seen.append((job_id, payload, state))
                return original(settings, kind, job_id, payload, **kwargs)

            with patch("conveyor.agents.agent_events.emit_event", spy):
                cleared = await queue.clear()
                cancel_ok, _ = await queue.cancel(running.id)
            self.assertFalse(cancel_ok)
            return cleared, running, one, two, seen

        cleared, running, one, two, seen = asyncio.run(scenario())
        self.assertEqual(cleared, 2)
        self.assertEqual(
            sorted((job_id, payload, state) for job_id, payload, state in seen),
            sorted([(one.id, {}, "cancelled"), (two.id, {}, "cancelled")]),
        )
        for job in (one, two):
            rows = self._events(queue, job.id, "task.cancelled")
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0]["payload_json"]), {})
            self.assertIsNone(rows[0]["session_id"])
        self.assertEqual(self._events(queue, running.id, "task.cancelled"), [])
        self.assertEqual((asyncio.run(queue.get_job(running.id))).state, QueueJobState.RUNNING)

        async def cancel_one():
            ok, _, job = await queue.enqueue("run", "three", self._msg("three"), NullPort(), self.runner)
            self.assertTrue(ok)
            self.assertTrue((await queue.cancel(job.id))[0])
            return job

        cancelled = asyncio.run(cancel_one())
        cancel_rows = self._events(queue, cancelled.id, "task.cancelled")
        clear_rows = self._events(queue, one.id, "task.cancelled")
        self.assertEqual(json.loads(cancel_rows[0]["payload_json"]), json.loads(clear_rows[0]["payload_json"]))
        self.assertEqual(cancel_rows[0]["kind"], clear_rows[0]["kind"])
        self.assertEqual(cancel_rows[0]["session_id"], clear_rows[0]["session_id"])

    def test_clear_race_with_other_dequeue_does_not_cancel_a_running_job(self):
        """Another JobQueue dequeues just before the UPDATE.

        The write lock is already held, so that dequeue waits or fails. A job
        that is running has no task.cancelled event.
        """
        first = self._queue()
        second = self._queue()

        async def scenario():
            ok_old, _, oldest = await first.enqueue(
                "run", "oldest", self._msg("oldest"), NullPort(), self.runner,
            )
            ok_new, _, other = await first.enqueue(
                "run", "other", self._msg("other"), NullPort(), self.runner,
            )
            self.assertTrue(ok_old and ok_new)
            real_get_conn = first._get_conn
            race = {"attempted": False, "finished": False, "job_id": None}

            def quick_conn():
                conn = sqlite3.connect(str(second._db_path()), timeout=0)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 0")
                return conn

            def race_dequeue():
                race["attempted"] = True

                def run():
                    second._get_conn = quick_conn
                    try:
                        job = asyncio.run(second.dequeue())
                        race["job_id"] = None if job is None else job.id
                    except sqlite3.OperationalError:
                        race["job_id"] = None

                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                thread.join(1.0)
                race["finished"] = not thread.is_alive()

            class _DequeueBeforeCancel:
                def __init__(self, conn):
                    self._conn = conn
                    self._raced = False

                def execute(self, sql, *args, **kwargs):
                    if (
                        not self._raced
                        and isinstance(sql, str)
                        and sql.lstrip().upper().startswith("UPDATE")
                        and "state = 'cancelled'" in sql
                    ):
                        self._raced = True
                        race_dequeue()
                    return self._conn.execute(sql, *args, **kwargs)

                def close(self):
                    self._conn.close()

                def __enter__(self):
                    self._conn.__enter__()
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return self._conn.__exit__(exc_type, exc, tb)

                def __getattr__(self, name):
                    return getattr(self._conn, name)

            def wrapped():
                return _DequeueBeforeCancel(real_get_conn())

            first._get_conn = wrapped
            try:
                cleared = await first.clear()
            finally:
                first._get_conn = real_get_conn
            return cleared, oldest, other, race

        cleared, oldest, other, race = asyncio.run(scenario())
        self.assertTrue(race["attempted"])
        self.assertTrue(race["finished"])
        self.assertEqual(cleared, 2)
        for job in (oldest, other):
            got = asyncio.run(first.get_job(job.id))
            if got.state == QueueJobState.RUNNING:
                self.assertEqual(self._events(first, job.id, "task.cancelled"), [])
            else:
                self.assertEqual(got.state, QueueJobState.CANCELLED)
                rows = self._events(first, job.id, "task.cancelled")
                self.assertEqual(len(rows), 1)
                self.assertEqual(json.loads(rows[0]["payload_json"]), {})
        # The other dequeue did not take the oldest job out from under clear.
        self.assertIsNone(race["job_id"])
        self.assertEqual(asyncio.run(first.get_job(oldest.id)).state, QueueJobState.CANCELLED)

    def test_completion_stores_redacted_error(self):
        queue = self._queue()

        async def scenario():
            ok, _, first = await queue.enqueue("run", "one", self._msg(), NullPort(), self.runner)
            self.assertTrue(ok)
            await queue.dequeue(require_idle=True)
            self.runner.current_job = None
            await queue.on_job_completed(
                queue_job_id=first.id, final_state="failed", error="token=supersecret123",
            )
            ok, _, second = await queue.enqueue("run", "two", self._msg(), NullPort(), self.runner)
            self.assertTrue(ok)
            await queue.dequeue(require_idle=True)
            self.runner.current_job = SimpleNamespace(
                id="runtime-job",
                error="password=hunter2hunter2",
                state=SimpleNamespace(value="failed"),
            )
            await queue.on_job_completed("runtime-job", queue_job_id=second.id)
            return first.id, second.id

        first_id, second_id = asyncio.run(scenario())
        self.assertEqual(self._error_of(queue, first_id), "token[REDACTED]")
        self.assertNotIn("supersecret123", self._error_of(queue, first_id) or "")
        self.assertEqual(self._error_of(queue, second_id), "password[REDACTED]")
        self.assertNotIn("hunter2hunter2", self._error_of(queue, second_id) or "")
        failed = self._events(queue, first_id, "task.failed")
        self.assertEqual(failed[0]["kind"], "task.failed")
        self.assertEqual(json.loads(failed[0]["payload_json"]), {"error": "token[REDACTED]"})

    def test_failed_start_finished_at_is_after_started_at(self):
        queue = self._queue()
        clock: list[datetime] = []

        def tick(*_args, **_kwargs):
            current = datetime(2020, 1, 1, 0, 0, len(clock), tzinfo=timezone.utc)
            clock.append(current)
            return current

        async def boom(_job):
            raise RuntimeError("start failed")

        async def scenario():
            ok, _, first = await queue.enqueue("run", "one", self._msg("one"), NullPort(), self.runner)
            ok_two, _, second = await queue.enqueue("run", "two", self._msg("two"), NullPort(), self.runner)
            self.assertTrue(ok and ok_two)
            claimed = await queue.dequeue(require_idle=True)
            self.assertEqual(claimed.id, first.id)
            queue.set_start_callback(boom)
            with patch("handlers.job_queue.datetime") as fake_datetime:
                fake_datetime.now.side_effect = tick
                await queue.on_job_completed(queue_job_id=first.id)
            return second.id

        second_id = asyncio.run(scenario())
        state, started_at, finished_at = self._times_of(queue, second_id)
        self.assertEqual(state, QueueJobState.FAILED.value)
        self.assertEqual(started_at, clock[1].isoformat())
        self.assertEqual(finished_at, clock[2].isoformat())
        self.assertGreater(datetime.fromisoformat(finished_at), datetime.fromisoformat(started_at))
