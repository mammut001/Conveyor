from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conveyor.agents.agent_events import EventStore, get_event_store
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.transcript_store import TranscriptStore
from conveyor.web.web_control import WebControl
from handlers.job_queue import JobQueue
import handlers.job_queue as job_queue

# Same statement TranscriptStore.list_sessions runs for the per-session job count.
_LIST_SESSIONS_SQL = """SELECT s.*,
       (SELECT COUNT(*) FROM queued_jobs q
        WHERE q.chat_id = COALESCE(s.source_chat_id, s.id)
          AND (s.channel IS NULL OR q.channel = s.channel)
          AND (s.operator_id IS NULL OR q.operator_id = s.operator_id)) AS job_count,
       (SELECT m.kind FROM session_messages m
        WHERE m.session_id = s.id
        ORDER BY m.created_at DESC, m.rowid DESC LIMIT 1) AS last_message_kind
FROM sessions s WHERE archived = 0
ORDER BY updated_at DESC LIMIT ?"""


def _settings(root: Path) -> SimpleNamespace:
    return SimpleNamespace(
        codex_memory_root=root,
        codex_task_root=root / "tasks",
        conveyor_max_pending_jobs=10,
        conveyor_event_retention_per_job=2000,
    )


def _queue(root: Path) -> JobQueue:
    queue = JobQueue()
    queue.configure(_settings(root), SimpleNamespace(current_job=None), recover=False)
    return queue


def _insert_job(
    queue: JobQueue,
    job_id: str,
    prompt: str | None,
    created_at: str,
    *,
    chat_id: str = "chat",
    channel: str = "web",
    operator_id: str = "op",
    metadata_json: str = "{}",
) -> None:
    conn = queue._get_conn()
    try:
        with conn:
            conn.execute(
                """INSERT INTO queued_jobs
                   (id, operator_id, channel, chat_id, mode, prompt, state,
                    created_at, updated_at, position, metadata_json)
                   VALUES (?, ?, ?, ?, 'run', ?, 'completed', ?, ?, 0, ?)""",
                (job_id, operator_id, channel, chat_id, prompt, created_at, created_at, metadata_json),
            )
    finally:
        conn.close()


def _old_preview(prompt: str | None) -> str:
    return truncate(redact_text(prompt or ""), 500)


class PromptPreviewCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        job_queue._PREVIEW_CACHE.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = _queue(Path(self.tmp.name))

    def tearDown(self) -> None:
        job_queue._PREVIEW_CACHE.clear()
        self.tmp.cleanup()

    def test_cold_and_warm_previews_match_the_old_expression(self) -> None:
        secret_sk = "sk-" + "a" * 24
        secret_gh = "ghp_" + "b" * 20
        prompts: dict[str, str | None] = {
            "none": None,
            "empty": "",
            "sk": f"token {secret_sk} end",
            "gh": f"token {secret_gh} end",
            "long": "汉字" * 300,
            "plain": "普通提示",
        }
        for index, (job_id, prompt) in enumerate(prompts.items()):
            _insert_job(self.queue, job_id, prompt, f"2020-01-01T00:00:00.{index:06d}Z")
        expected = {job_id: _old_preview(prompt) for job_id, prompt in prompts.items()}
        non_str = sum(not isinstance(prompt, str) for prompt in prompts.values())
        counts = {"redact": 0, "truncate": 0}
        real_redact = job_queue.redact_text
        real_truncate = job_queue.truncate

        def counting_redact(text: str) -> str:
            counts["redact"] += 1
            return real_redact(text)

        def counting_truncate(text: str, limit: int = 3900) -> str:
            counts["truncate"] += 1
            return real_truncate(text, limit)

        with patch.object(job_queue, "redact_text", counting_redact), \
             patch.object(job_queue, "truncate", counting_truncate):
            cold = self.queue.list_jobs()
            after_cold = dict(counts)
            warm = self.queue.list_jobs()

        self.assertEqual(cold, warm)
        by_id = {item["id"]: item for item in warm}
        self.assertEqual(set(by_id), set(prompts))
        for job_id, prompt in prompts.items():
            self.assertEqual(by_id[job_id]["prompt_preview"], expected[job_id])
            self.assertNotIn("prompt", by_id[job_id])
            if isinstance(prompt, str):
                key = hashlib.sha256(prompt.encode("utf-8", "surrogatepass")).digest()
                self.assertEqual(job_queue._PREVIEW_CACHE[key], expected[job_id])
        self.assertNotIn(secret_sk, " ".join(job_queue._PREVIEW_CACHE.values()))
        self.assertNotIn(secret_gh, " ".join(job_queue._PREVIEW_CACHE.values()))
        for key in job_queue._PREVIEW_CACHE:
            self.assertIsInstance(key, bytes)
            self.assertEqual(len(key), 32)
        # None is not cached; every str prompt, including '', is.
        self.assertEqual(after_cold, {"redact": len(prompts), "truncate": len(prompts)})
        self.assertEqual(counts["redact"], after_cold["redact"] + non_str)
        self.assertEqual(counts["truncate"], after_cold["truncate"] + non_str)
        self.assertIn("[REDACTED]", by_id["sk"]["prompt_preview"])
        self.assertIn("[REDACTED]", by_id["gh"]["prompt_preview"])
        self.assertGreater(len(prompts["long"]), 500)
        self.assertLessEqual(len(by_id["long"]["prompt_preview"]), 500)

        # SQLite refuses a lone surrogate, so the digest path is checked directly.
        surrogate = "前缀\ud800后缀"
        with patch.object(job_queue, "redact_text", counting_redact), \
             patch.object(job_queue, "truncate", counting_truncate):
            before = counts["redact"]
            first = job_queue._prompt_preview(surrogate)
            second = job_queue._prompt_preview(surrogate)
        self.assertEqual(first, _old_preview(surrogate))
        self.assertEqual(second, first)
        self.assertEqual(counts["redact"], before + 1)

    def test_preview_cache_keeps_at_most_2048_entries(self) -> None:
        first = "first-unique-prompt"
        job_queue._prompt_preview(first)
        for index in range(2048):
            job_queue._prompt_preview(f"other-{index}")
        self.assertEqual(len(job_queue._PREVIEW_CACHE), 2048)
        self.assertNotIn(
            hashlib.sha256(first.encode("utf-8", "surrogatepass")).digest(),
            job_queue._PREVIEW_CACHE,
        )
        recent = "other-2047"
        recent_key = hashlib.sha256(recent.encode("utf-8", "surrogatepass")).digest()
        self.assertIn(recent_key, job_queue._PREVIEW_CACHE)
        with patch.object(job_queue, "redact_text", side_effect=AssertionError("cached")):
            self.assertEqual(job_queue._prompt_preview(recent), _old_preview(recent))
        with patch.object(job_queue, "redact_text", side_effect=lambda text: text) as redacted:
            self.assertEqual(job_queue._prompt_preview(first), _old_preview(first))
            self.assertGreaterEqual(redacted.call_count, 1)


class QueuedJobsChatIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.queue = _queue(self.root)
        self.store = TranscriptStore(self.queue._db_path())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _plan(self) -> str:
        conn = sqlite3.connect(self.queue._db_path())
        try:
            rows = conn.execute("EXPLAIN QUERY PLAN " + _LIST_SESSIONS_SQL, (50,)).fetchall()
        finally:
            conn.close()
        return "\n".join(str(row[3]) for row in rows)

    def test_index_is_chat_channel_operator_without_created_at(self) -> None:
        conn = self.queue._get_conn()
        try:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_queued_jobs_chat'"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        sql = str(row[0])
        self.assertIn("chat_id", sql)
        self.assertIn("channel", sql)
        self.assertIn("operator_id", sql)
        self.assertNotIn("created_at", sql)

    def test_list_sessions_count_is_unchanged_and_uses_the_index(self) -> None:
        self.store.ensure_session("s1", channel="web", operator_id="op", source_chat_id="c1", title="one")
        self.store.ensure_session("s2", channel="telegram", operator_id="op", source_chat_id="c2", title="two")
        self.store.ensure_session("s3", channel="web", operator_id="op", source_chat_id="c3", title="three")
        jobs = [
            ("j1", "op", "web", "c1"),
            ("j2", "op", "web", "c1"),
            ("j3", "op", "telegram", "c1"),
            ("j4", "other", "web", "c1"),
            ("j5", "op", "web", "s1"),
            ("j6", "op", "telegram", "c2"),
            ("j7", "other", "telegram", "c2"),
        ]
        for index, (job_id, operator_id, channel, chat_id) in enumerate(jobs):
            _insert_job(
                self.queue, job_id, "prompt", f"2020-01-01T00:00:00.{index:06d}Z",
                chat_id=chat_id, channel=channel, operator_id=operator_id,
            )

        indexed = self.store.list_sessions()
        self.assertEqual(
            {item["id"]: item["job_count"] for item in indexed},
            {"s1": 2, "s2": 1, "s3": 0},
        )
        self.assertIn(
            "SEARCH q USING COVERING INDEX idx_queued_jobs_chat (chat_id=?)",
            self._plan(),
        )

        conn = sqlite3.connect(self.queue._db_path())
        try:
            conn.execute("DROP INDEX idx_queued_jobs_chat")
            conn.commit()
        finally:
            conn.close()
        scanned_plan = self._plan()
        self.assertIn("SCAN q", scanned_plan)
        self.assertNotIn("idx_queued_jobs_chat", scanned_plan)
        scanned = self.store.list_sessions()
        self.assertEqual(scanned, indexed)

        reopened = self.queue._get_conn()
        reopened.close()
        self.assertIn(
            "SEARCH q USING COVERING INDEX idx_queued_jobs_chat (chat_id=?)",
            self._plan(),
        )
        self.assertEqual(self.store.list_sessions(), indexed)


class SingleJobLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings = _settings(self.root)
        self.queue = JobQueue()
        self.queue.configure(self.settings, SimpleNamespace(current_job=None), recover=False)
        self.control = WebControl(self.settings, SimpleNamespace(current_job=None), self.queue)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_job_snapshot_matches_list_jobs_window_without_listing(self) -> None:
        for index in range(501):
            _insert_job(self.queue, f"j{index:04d}", f"prompt {index}", f"2020-01-01T00:00:00.{index:06d}Z")
        listed = {item["id"]: item for item in self.queue.list_jobs(500)}
        newest, edge, oldest = "j0500", "j0001", "j0000"
        self.assertIn(newest, listed)
        self.assertIn(edge, listed)
        self.assertNotIn(oldest, listed)

        def _forbid_list(*_args, **_kwargs):
            raise AssertionError("job_snapshot must not call list_jobs")

        self.queue.list_jobs = _forbid_list
        self.assertEqual(self.queue.job_snapshot(newest), listed[newest])
        self.assertEqual(self.queue.job_snapshot(edge), listed[edge])
        self.assertIsNone(self.queue.job_snapshot(oldest))
        self.assertIsNone(self.queue.job_snapshot("missing"))

    def test_get_job_latest_event_matches_the_2000_row_read(self) -> None:
        for job_id in ("j0", "j1", "j2000"):
            _insert_job(self.queue, job_id, "prompt", "2020-01-02T00:00:00Z")
        store = get_event_store(self.settings)
        conn = store._connect()
        try:
            with conn:
                for job_id, count in (("j1", 1), ("j2000", 2000)):
                    conn.executemany(
                        """INSERT INTO agent_events
                           (event_id, job_id, session_id, sequence, timestamp, kind,
                            tool_call_id, correlation_id, payload_json, schema_version)
                           VALUES (?, ?, NULL, ?, '2020-01-01T00:00:00Z', 'note', NULL, NULL, ?, 1)""",
                        [
                            (f"{job_id}-{seq}", job_id, seq, json.dumps({"n": seq}))
                            for seq in range(1, count + 1)
                        ],
                    )
        finally:
            conn.close()

        def expected(job_id: str):
            events = store.list(job_id, limit=2000)
            return events[-1].to_dict() if events else None

        wanted = {job_id: expected(job_id) for job_id in ("j0", "j1", "j2000")}
        self.assertIsNone(wanted["j0"])
        self.assertEqual(wanted["j1"]["sequence"], 1)
        self.assertEqual(wanted["j2000"]["sequence"], 2000)

        with patch.object(EventStore, "list", side_effect=RuntimeError("list")):
            for job_id in ("j0", "j1", "j2000"):
                item = self.control.get_job(job_id)
                self.assertIsNotNone(item)
                assert item is not None
                self.assertEqual(item["id"], job_id)
                self.assertEqual(item["latest_event"], wanted[job_id])
                self.assertEqual(item["changed_files"], [])


if __name__ == "__main__":
    unittest.main()
