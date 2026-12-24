from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from channel import InboundMessage
from conveyor.core.redaction import truncate
from handlers.job_delivery import deliver_result
from handlers.job_progress import COMPACT_FALLBACK_TEXT, JobProgress, PLACEHOLDER_TEXT
from handlers.job_queue import JobQueue
from handlers.jobs import _execute_codex_job
from runner import JobMode, JobState
from runner.pooled import PooledRunner


class FakePort:
    def __init__(self, *, edit_works: bool = True, send_card_raises: bool = False) -> None:
        self.edit_works = edit_works
        self.send_card_raises = send_card_raises
        self.replies: list[str] = []
        self.edits: list[tuple[str, str]] = []
        self.sent_new: list[str] = []
        self.cards: list[dict] = []

    async def reply(self, msg, text):
        self.replies.append(text)
        return "ph-1"

    async def edit_progress(self, msg, placeholder_id, text):
        if self.edit_works:
            self.edits.append((placeholder_id, text))
            return True
        return False

    async def send_new(self, msg, text):
        self.sent_new.append(text)
        return f"msg-{len(self.sent_new)}"

    def shown_count(self, text: str) -> int:
        # Only accepted edits and send_new messages are actually shown to the user.
        return sum(1 for _, t in self.edits if t == text) + sum(1 for t in self.sent_new if t == text)


class FakeFeishuPort(FakePort):
    async def send_card(self, msg, card):
        if self.send_card_raises:
            raise RuntimeError("card send failed")
        self.cards.append(card)
        return "card-1"


def _make_settings(tmp_dir: str, progress_mode: str = "compact") -> SimpleNamespace:
    return SimpleNamespace(
        codex_memory_root=Path(tmp_dir),
        conveyor_progress_mode=progress_mode,
        conveyor_session_enabled=False,
        conveyor_max_jobs_per_hour=60,
        conveyor_max_pending_jobs=20,
        chat_history_turns=6,
        agent_parallel_jobs=1,
    )


def _make_msg(channel: str = "telegram", chat_id: str = "chat-1") -> InboundMessage:
    return InboundMessage(
        channel=channel,
        operator_id="op-1",
        chat_id=chat_id,
        message_id="m-1",
        text="run task",
    )


def _run_job(tmp_dir: str, mode: str, port: FakePort, job, progress_events: list[str]) -> None:
    settings = _make_settings(tmp_dir, mode)

    class StubRunner:
        def __init__(self) -> None:
            self.settings = settings
            self.current_job = None

        async def start(self, _mode, _prompt, on_progress, **_options):
            for text in progress_events:
                await on_progress(text)
            return job

    queue = JobQueue(max_length=10)
    queue.configure(settings, runner=None, recover=False)
    with patch("handlers.job_queue.get_job_queue", return_value=queue):
        asyncio.run(_execute_codex_job(_make_msg(), port, StubRunner(), JobMode.RUN, "run task"))


class JobProgressAndDeliveryTests(unittest.TestCase):
    def test_mode_by_edit_matrix_shows_answer_once(self) -> None:
        answer = "Final answer under 3000 chars."
        for mode in ("verbose", "compact", "quiet"):
            for edit_works in (True, False):
                with self.subTest(mode=mode, edit_works=edit_works):
                    with tempfile.TemporaryDirectory() as tmp:
                        port = FakePort(edit_works=edit_works)
                        job = SimpleNamespace(
                            id="job-matrix",
                            state=JobState.COMPLETED,
                            summary=answer,
                            error=None,
                            last_event=None,
                        )
                        _run_job(tmp, mode, port, job, ["working...", answer])
                        self.assertEqual(port.replies, [PLACEHOLDER_TEXT])
                        self.assertEqual(port.shown_count(answer), 1,
                                         f"edits={port.edits} sent_new={port.sent_new}")

    def test_long_summary_over_3000_chars_delivered_in_quiet_mode(self) -> None:
        long_summary = "x" * 3500
        with tempfile.TemporaryDirectory() as tmp:
            port = FakePort(edit_works=True)
            job = SimpleNamespace(
                id="job-long",
                state=JobState.COMPLETED,
                summary=long_summary,
                error=None,
                last_event=None,
            )
            # Matches runner/operators/run.py::_completed_message truncating at 3000 chars.
            _run_job(tmp, "quiet", port, job, [truncate(long_summary, 3000)])
            self.assertEqual(port.edits, [])
            self.assertEqual(port.sent_new, [long_summary])

    def test_failed_job_in_quiet_mode_shows_error_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            port = FakePort(edit_works=False)
            job = SimpleNamespace(
                id="job-err",
                state=JobState.FAILED,
                summary=None,
                error="boom",
                last_event=None,
            )
            _run_job(tmp, "quiet", port, job, ["boom"])
            self.assertEqual(port.sent_new, ["boom"])

    def test_cancelled_job_in_quiet_mode_shows_cancelled_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            port = FakePort(edit_works=False)
            job = SimpleNamespace(
                id="job-cancel",
                state=JobState.CANCELLED,
                summary=None,
                error=None,
                last_event="cancelled",
            )
            _run_job(tmp, "quiet", port, job, ["Cancelled job job-cancel."])
            self.assertEqual(port.sent_new, ["Cancelled job job-cancel."])

    def test_cancelled_job_with_error_on_port_without_send_notice_delivers_as_before(self) -> None:
        for summary, expected_final, expected_sent in (
            (None, "[error] cancelled", ["cancelled"]),
            ("partial summary", "partial summary", ["partial summary"]),
        ):
            with self.subTest(summary=summary):
                port = FakePort(edit_works=False)
                job = SimpleNamespace(
                    id="job-cancel-err",
                    state=JobState.CANCELLED,
                    summary=summary,
                    error="cancelled",
                    last_event="cancelled",
                )
                final = asyncio.run(
                    deliver_result(job, _make_msg(), port, "ph-1", PLACEHOLDER_TEXT, PLACEHOLDER_TEXT)
                )
                self.assertEqual(final, expected_final)
                self.assertEqual(port.sent_new, expected_sent)

    def test_compact_skips_edit_when_tool_line_matches_shown(self) -> None:
        port = FakePort(edit_works=True)
        progress = JobProgress(_make_msg(), port, None, "compact", None, "ph-1")

        async def _run() -> None:
            await progress("🔧 step 1")
            await progress("intermediate prose")
            await progress("🔧 step 1")

        asyncio.run(_run())
        self.assertEqual(port.edits, [("ph-1", "🔧 step 1")])
        self.assertEqual(progress.last_seen, "🔧 step 1")
        self.assertEqual(progress.shown, "🔧 step 1")

    def test_compact_after_latch_sends_only_one_fallback_and_keeps_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            port = FakePort(edit_works=False)
            job = SimpleNamespace(
                id="job-compact-latch",
                state=JobState.COMPLETED,
                summary="done",
                error=None,
                last_event=None,
            )
            _run_job(tmp, "compact", port, job, ["🔧 step 1", "🔧 step 2", "🔧 step 3", "done"])
            self.assertEqual(port.sent_new, [COMPACT_FALLBACK_TEXT, "done"])

    def test_feishu_send_card_failure_falls_back_to_send_new(self) -> None:
        msg = _make_msg(channel="feishu")

        ok_job = SimpleNamespace(id="job-ok", state=JobState.COMPLETED, summary="summary text", error=None)
        port_ok = FakeFeishuPort(send_card_raises=True)
        final_ok = asyncio.run(deliver_result(ok_job, msg, port_ok, "ph-1", PLACEHOLDER_TEXT, PLACEHOLDER_TEXT))
        self.assertEqual(final_ok, "summary text")
        self.assertEqual(port_ok.cards, [])
        self.assertEqual(port_ok.sent_new, ["summary text"])

        err_job = SimpleNamespace(id="job-fail", state=JobState.FAILED, summary=None, error="bad input")
        port_err = FakeFeishuPort(send_card_raises=True)
        final_err = asyncio.run(deliver_result(err_job, msg, port_err, "ph-1", PLACEHOLDER_TEXT, PLACEHOLDER_TEXT))
        self.assertEqual(final_err, "[error] bad input")
        self.assertEqual(port_err.cards, [])
        self.assertEqual(port_err.sent_new, ["bad input"])

    def test_quota_retry_binds_second_job_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _make_settings(tmp, "compact")
            settings.workers_enabled = True
            port = FakePort(edit_works=False)
            job1 = SimpleNamespace(
                id="job-1", state=JobState.FAILED, summary=None, error="quota exceeded", last_event=None,
            )
            job2 = SimpleNamespace(
                id="job-2", state=JobState.COMPLETED, summary="retried ok", error=None, last_event=None,
            )
            jobs = [job1, job2]
            bind_events: list[str] = []

            class FakePooledRunner(PooledRunner):
                def __init__(self) -> None:
                    self.settings = settings
                    self._active_backend = None

                async def start(self, _mode, _prompt, on_progress, **_options):
                    job = jobs.pop(0)
                    if job.summary:
                        await on_progress(job.summary)
                    return job

                async def handle_job_failure(self, job):
                    return job is job1

                async def has_job_changes(self, _job):
                    return False

                async def peek_next_worker(self):
                    return {"id": "claude-code", "label": "Claude Code"}

            queue = MagicMock()
            queue.bind_runtime_job.side_effect = lambda qid, job: bind_events.append(f"runtime:{qid}:{job.id}")

            async def _noop(*_args, **_kwargs):
                return None

            queue.on_job_completed = _noop

            def fake_bind_live(_settings, qid, _runner):
                bind_events.append(f"live:{qid}")

            with (
                patch("handlers.job_queue.get_job_queue", return_value=queue),
                patch("conveyor.core.runtime_control.bind_live_job", side_effect=fake_bind_live),
            ):
                asyncio.run(
                    _execute_codex_job(
                        _make_msg(), port, FakePooledRunner(), JobMode.RUN, "fix bug", queue_job_id="q-99",
                    )
                )

            self.assertEqual(job1.external_id, "q-99")
            self.assertEqual(job2.external_id, "q-99")
            self.assertEqual(
                bind_events,
                ["runtime:q-99:job-1", "live:q-99", "runtime:q-99:job-2", "live:q-99"],
            )
            self.assertIn("retried ok", port.sent_new)


if __name__ == "__main__":
    unittest.main()
