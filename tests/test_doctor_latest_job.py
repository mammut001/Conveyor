"""Regression tests for scripts.doctor.check_latest_job."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.doctor import check_latest_job  # noqa: E402


def _make_job(
    task_root: Path,
    job_id: str,
    *,
    metadata: dict | str | None = None,
    attempt_events: list[dict] | None = None,
    final_text: str | None = None,
) -> Path:
    job_dir = task_root / "logs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    if metadata is not None:
        raw = metadata if isinstance(metadata, str) else json.dumps(metadata)
        (job_dir / "job.json").write_text(raw, encoding="utf-8")
    if attempt_events is not None:
        lines = [json.dumps(event) for event in attempt_events]
        (job_dir / "attempt-1.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if final_text is not None:
        (job_dir / "attempt-1-final.txt").write_text(final_text, encoding="utf-8")
    return job_dir


def _iso_minutes_ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _by_name(results):
    return {result.name: result for result in results}


class CheckLatestJobTests(unittest.TestCase):
    def _run(self, task_root: Path):
        return check_latest_job(SimpleNamespace(codex_task_root=task_root))

    def test_no_logs_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = self._run(Path(tmp))
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].ok)
        self.assertIn("no logs found", results[0].detail)

    def test_newest_cancelled_falls_back_to_previous_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = _make_job(
                root,
                "20261224-010000-good",
                metadata={"state": "completed", "finished_at": "2026-12-24T01:05:00+00:00"},
                attempt_events=[{"type": "turn.completed"}],
                final_text="all done",
            )
            _make_job(
                root,
                "20261224-020000-cancelled",
                metadata={"state": "cancelled", "finished_at": "2026-12-24T02:01:00+00:00"},
                attempt_events=[{"type": "turn.started"}],
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertTrue(all(result.ok for result in results), results)
        self.assertEqual(by_name["latest job"].detail, str(good))
        self.assertTrue(by_name["latest completed"].ok)
        self.assertTrue(by_name["latest final"].ok)

    def test_newest_running_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                "running-recent",
                metadata={"state": "running", "started_at": _iso_minutes_ago(5)},
                attempt_events=[{"type": "turn.started"}],
            )
            results = self._run(root)
        self.assertTrue(all(result.ok for result in results), results)
        self.assertIn("no finished job", results[0].detail)

    def test_only_stale_running_job_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                "running-stuck",
                metadata={"state": "running", "started_at": _iso_minutes_ago(95)},
                attempt_events=[{"type": "turn.started"}],
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertIn("no finished job", by_name["latest job"].detail)
        self.assertFalse(by_name["stale running job"].ok)
        self.assertIn("running-stuck", by_name["stale running job"].detail)

    def test_stale_running_job_older_than_newer_completed_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                "running-stuck",
                metadata={"state": "running", "started_at": _iso_minutes_ago(95)},
                attempt_events=[{"type": "turn.started"}],
            )
            good = _make_job(
                root,
                "completed-good",
                metadata={"state": "completed", "finished_at": _iso_minutes_ago(10)},
                attempt_events=[{"type": "turn.completed"}],
                final_text="all done",
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertEqual(by_name["latest job"].detail, str(good))
        self.assertTrue(by_name["latest completed"].ok)
        self.assertFalse(by_name["stale running job"].ok)
        self.assertIn("running-stuck", by_name["stale running job"].detail)

    def test_stale_running_job_with_unreadable_start_uses_folder_time(self) -> None:
        old_id = (datetime.now(timezone.utc) - timedelta(minutes=120)).strftime("%Y%m%d-%H%M%S-stuck")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                old_id,
                metadata={"state": "running", "started_at": "not-a-timestamp"},
                attempt_events=[{"type": "turn.started"}],
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertFalse(by_name["stale running job"].ok)
        self.assertIn(old_id, by_name["stale running job"].detail)

    def test_queued_and_interrupted_jobs_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = _make_job(
                root,
                "20261224-010000-good",
                metadata={"state": "completed", "finished_at": "2026-12-24T01:05:00+00:00"},
                attempt_events=[{"kind": "assistant.completed"}],
                final_text="finished ok",
            )
            _make_job(
                root,
                "20261224-020000-interrupted",
                metadata={"state": "interrupted", "started_at": "2026-12-24T02:00:00+00:00"},
            )
            _make_job(
                root,
                "20261224-030000-queued",
                metadata={"state": "queued", "started_at": "2026-12-24T03:00:00+00:00"},
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertTrue(all(result.ok for result in results), results)
        self.assertEqual(by_name["latest job"].detail, str(good))

    def test_only_cancelled_jobs_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                "20261224-010000-cancel1",
                metadata={"state": "cancelled", "finished_at": "2026-12-24T01:01:00+00:00"},
            )
            _make_job(
                root,
                "20261224-020000-cancel2",
                metadata={"state": "cancelled", "finished_at": "2026-12-24T02:01:00+00:00"},
                attempt_events=[{"type": "turn.started"}],
            )
            results = self._run(root)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].ok)
        self.assertIn("no finished job", results[0].detail)

    def test_newest_completed_without_completion_event_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                "20261224-010000-good",
                metadata={"state": "completed", "finished_at": "2026-12-24T01:05:00+00:00"},
                attempt_events=[{"type": "turn.completed"}],
                final_text="all done",
            )
            _make_job(
                root,
                "20261224-020000-broken",
                metadata={"state": "completed", "finished_at": "2026-12-24T02:05:00+00:00"},
                attempt_events=[{"type": "turn.started"}],
                final_text="partial output",
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertFalse(by_name["latest completed"].ok)
        self.assertEqual(by_name["latest completed"].detail, "completion event missing")

    def test_newest_completed_without_final_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                "20261224-020000-nofinal",
                metadata={"state": "completed", "finished_at": "2026-12-24T02:05:00+00:00"},
                attempt_events=[{"type": "turn.completed"}],
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertTrue(by_name["latest completed"].ok)
        self.assertFalse(by_name["latest final"].ok)
        self.assertEqual(by_name["latest final"].detail, "missing final file")

    def test_newest_failed_job_is_not_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_job(
                root,
                "20261224-010000-good",
                metadata={"state": "completed", "finished_at": "2026-12-24T01:05:00+00:00"},
                attempt_events=[{"type": "turn.completed"}],
                final_text="all done",
            )
            failed = _make_job(
                root,
                "20261224-020000-failed",
                metadata={"state": "failed", "finished_at": "2026-12-24T02:05:00+00:00"},
                attempt_events=[{"type": "turn.failed"}],
            )
            results = self._run(root)
        by_name = _by_name(results)
        self.assertEqual(by_name["latest job"].detail, str(failed))
        self.assertFalse(by_name["latest completed"].ok)
        self.assertFalse(by_name["latest final"].ok)

    def test_unreadable_or_missing_metadata_is_not_skipped(self) -> None:
        for label, meta in [("missing", None), ("corrupt", "{not json")]:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _make_job(
                    root,
                    "20261224-010000-good",
                    metadata={"state": "completed", "finished_at": "2026-12-24T01:05:00+00:00"},
                    attempt_events=[{"type": "turn.completed"}],
                    final_text="all done",
                )
                bad = _make_job(
                    root,
                    "20261224-020000-bad",
                    metadata=meta,
                )
                results = self._run(root)
                by_name = _by_name(results)
                self.assertEqual(by_name["latest job"].detail, str(bad))
                self.assertFalse(by_name["latest attempt"].ok)
                self.assertFalse(by_name["latest final"].ok)


if __name__ == "__main__":
    unittest.main()
