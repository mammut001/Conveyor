"""Tests for supervisor task-detail read performance fixes:
- One target_identity call per get_scoped_task, plus one recheck when the
  caller passed no valid acceptance and a record exists.
- Bounded LRU cache for redacted execution-output previews.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conveyor.agents import agent_supervisor as ags
from conveyor.agents.supervisor.runtime import tasks as runtime_tasks
from conveyor.agents.supervisor.service import scoped_tasks
from conveyor.agents.supervisor.service.common import MAX_EXEC_OUTPUT_PREVIEW_CHARS
from conveyor.core.config import Settings
from conveyor.core.redaction import redact_text, truncate


def _make_settings(root: Path) -> Settings:
    workspace = root / "workspace"
    task_root = root / "tasks"
    mem_root = root / "memory"
    for d in (workspace, task_root, mem_root):
        d.mkdir(parents=True, exist_ok=True)
    return Settings(
        telegram_bot_token="",
        telegram_allowed_user_id=1,
        codex_workspace_root=workspace,
        codex_bin="/bin/echo",
        codex_task_root=task_root,
        codex_model=None,
        codex_timeout_seconds=30,
        telegram_progress_seconds=5,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=mem_root,
        user_timezone="UTC",
        conveyor_web_enabled=True,
        conveyor_web_host="127.0.0.1",
        conveyor_web_port=0,
        conveyor_web_token="tok-task-detail-speed-0123456789abcdef",
        chat_mode="off",
        chat_base_url=None,
        chat_api_key=None,
        chat_model=None,
        chat_tools_enabled=False,
        agent_supervisor_enabled=True,
        agent_supervisor_analyst_executor="echo",
        agent_supervisor_implementer_executor="echo",
        agent_supervisor_reviewer_executor="echo",
        agent_supervisor_max_repair_rounds=1,
        agent_supervisor_task_timeout_seconds=25,
        agent_supervisor_validation_commands=(),
    )


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Speed Test"], check=True)
    (repo_dir / "README.md").write_text("# Speed Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _create_bound_task(settings: Settings, repo_dir: Path, sha: str) -> dict:
    task = ags.create_task(
        settings,
        goal="check read path speed",
        repo_path=str(repo_dir),
        worktree_path=str(repo_dir),
        branch="main",
        base_sha=sha,
    )
    return ags.transition(settings, task["id"], "analyzing", stage="analysis", current_sha=sha)


class TestTaskDetailFingerprintOnce(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root)
        self.repo = self.root / "repo"
        self.sha = _init_git_repo(self.repo)
        self.task = _create_bound_task(self.settings, self.repo, self.sha)
        self.tid = self.task["id"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_get_and_count_target_identity(self) -> tuple[dict, int]:
        real_target_identity = runtime_tasks.target_identity
        calls = 0

        def counting_target_identity(wp: str) -> dict[str, str]:
            nonlocal calls
            calls += 1
            return real_target_identity(wp)

        with patch.object(runtime_tasks, "target_identity", side_effect=counting_target_identity):
            detail = scoped_tasks.get_scoped_task(self.settings, self.tid)
        return detail, calls

    def test_absent_acceptance(self) -> None:
        expected_summary = redact_text(ags.summary(self.settings, self.tid))
        detail, calls = self._run_get_and_count_target_identity()
        self.assertEqual(calls, 0)
        self.assertIsNone(detail["acceptance"])
        self.assertEqual(detail["summary"], expected_summary)
        self.assertNotIn("验收:", detail["summary"])

    def test_passed_acceptance_calls_target_identity_once(self) -> None:
        ags.record_acceptance(
            self.settings,
            self.tid,
            sha=self.sha,
            passed=True,
            evidence="ok sk-testsecret1234567890abcdef",
        )
        expected_summary = redact_text(ags.summary(self.settings, self.tid))
        detail, calls = self._run_get_and_count_target_identity()
        self.assertEqual(calls, 1)
        self.assertIsNotNone(detail["acceptance"])
        self.assertTrue(detail["acceptance"]["passed"])
        self.assertNotIn("sk-testsecret1234567890abcdef", detail["acceptance"]["evidence"])
        self.assertEqual(detail["summary"], expected_summary)
        self.assertIn(f"验收: 通过 @ {self.sha}", detail["summary"])

    def test_failed_acceptance_calls_target_identity_once(self) -> None:
        ags.record_acceptance(
            self.settings,
            self.tid,
            sha=self.sha,
            passed=False,
            issues=["boom"],
            evidence="fail detail",
        )
        expected_summary = redact_text(ags.summary(self.settings, self.tid))
        detail, calls = self._run_get_and_count_target_identity()
        self.assertEqual(calls, 1)
        self.assertIsNotNone(detail["acceptance"])
        self.assertFalse(detail["acceptance"]["passed"])
        self.assertEqual(detail["summary"], expected_summary)
        self.assertIn(f"验收: 未通过 @ {self.sha}", detail["summary"])

    def test_stale_acceptance_rechecks_before_marking_invalid(self) -> None:
        ags.record_acceptance(self.settings, self.tid, sha=self.sha, passed=True, evidence="ok")
        (self.repo / "README.md").write_text("# Changed content\n", encoding="utf-8")
        expected_summary = redact_text(ags.summary(self.settings, self.tid))
        detail, calls = self._run_get_and_count_target_identity()
        # Caller lookup plus summary()'s recheck before it prints 已失效.
        self.assertEqual(calls, 2)
        self.assertIsNone(detail["acceptance"])
        self.assertEqual(detail["summary"], expected_summary)
        self.assertIn("验收: 已失效（目标内容变化或未执行算子验证），需重新验证", detail["summary"])

    def test_summary_none_rechecks_pass_recorded_in_the_gap(self) -> None:
        # Caller already observed "no valid acceptance". The pass lands after that.
        self.assertIsNone(ags.effective_acceptance(self.settings, self.tid))
        ags.record_acceptance(self.settings, self.tid, sha=self.sha, passed=True, evidence="ok")
        text = ags.summary(self.settings, self.tid, acceptance=None)
        self.assertIn(f"验收: 通过 @ {self.sha}", text)
        self.assertNotIn("已失效", text)

    def test_summary_two_arg_call_still_works(self) -> None:
        ags.record_acceptance(self.settings, self.tid, sha=self.sha, passed=True, evidence="ok")
        text = ags.summary(self.settings, self.tid)
        self.assertIn(f"验收: 通过 @ {self.sha}", text)


class TestExecutionOutputPreviewCache(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root)
        self.evidence_dir = self.settings.codex_memory_root / "state" / "agent_supervisor_evidence"
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        with scoped_tasks._EXEC_PREVIEW_CACHE_LOCK:
            scoped_tasks._EXEC_PREVIEW_CACHE.clear()

    def tearDown(self) -> None:
        with scoped_tasks._EXEC_PREVIEW_CACHE_LOCK:
            scoped_tasks._EXEC_PREVIEW_CACHE.clear()
        self._tmp.cleanup()

    def test_cache_hit_avoids_rereading_and_redacting(self) -> None:
        out_file = self.evidence_dir / "exec-1.txt"
        raw = "  hello world sk-testsecret1234567890abcdef  \n" + ("x" * 5000)
        out_file.write_text(raw, encoding="utf-8")
        expected = truncate(redact_text(raw), MAX_EXEC_OUTPUT_PREVIEW_CHARS)

        real_read_text = Path.read_text
        reads = 0

        def counting_read_text(path_obj: Path, *args, **kwargs):
            nonlocal reads
            if path_obj.name == "exec-1.txt":
                reads += 1
            return real_read_text(path_obj, *args, **kwargs)

        with patch.object(Path, "read_text", new=counting_read_text):
            first = scoped_tasks._safe_read_execution_output(self.settings, str(out_file))
            second = scoped_tasks._safe_read_execution_output(self.settings, str(out_file))

        self.assertEqual(reads, 1)
        self.assertEqual(first, expected)
        self.assertEqual(second, expected)
        self.assertLessEqual(len(first or ""), MAX_EXEC_OUTPUT_PREVIEW_CHARS)

    def test_rewrite_returns_new_preview(self) -> None:
        out_file = self.evidence_dir / "exec-rewrite.txt"
        out_file.write_text("first output", encoding="utf-8")
        self.assertEqual(scoped_tasks._safe_read_execution_output(self.settings, str(out_file)), "first output")

        # Replace atomically (new inode) and also cover size/mtime change.
        tmp_file = self.evidence_dir / "exec-rewrite.tmp"
        tmp_file.write_text("second output updated", encoding="utf-8")
        os.replace(tmp_file, out_file)
        self.assertEqual(
            scoped_tasks._safe_read_execution_output(self.settings, str(out_file)),
            "second output updated",
        )

    def test_missing_file_returns_none_and_is_not_cached(self) -> None:
        out_file = self.evidence_dir / "exec-missing.txt"
        self.assertIsNone(scoped_tasks._safe_read_execution_output(self.settings, str(out_file)))
        with scoped_tasks._EXEC_PREVIEW_CACHE_LOCK:
            self.assertEqual(len(scoped_tasks._EXEC_PREVIEW_CACHE), 0)

        out_file.write_text("appeared later", encoding="utf-8")
        self.assertEqual(scoped_tasks._safe_read_execution_output(self.settings, str(out_file)), "appeared later")

    def test_outside_allowed_roots_returns_none_even_after_cache_hit(self) -> None:
        allowed_file = self.evidence_dir / "exec-allowed.txt"
        allowed_file.write_text("safe content", encoding="utf-8")
        self.assertEqual(scoped_tasks._safe_read_execution_output(self.settings, str(allowed_file)), "safe content")

        outside_file = self.root / "outside.txt"
        outside_file.write_text("secret outside", encoding="utf-8")
        # Prime cache with a matching stat tuple for outside_file to prove checks run first.
        st = outside_file.stat()
        with scoped_tasks._EXEC_PREVIEW_CACHE_LOCK:
            scoped_tasks._EXEC_PREVIEW_CACHE[(str(outside_file.resolve()), st.st_mtime_ns, st.st_size, st.st_ino)] = (
                "cached leak"
            )
        self.assertIsNone(scoped_tasks._safe_read_execution_output(self.settings, str(outside_file)))

        # Symlink inside allowed roots swapped to point outside must also return None.
        link = self.evidence_dir / "exec-link.txt"
        os.symlink(allowed_file, link)
        self.assertEqual(scoped_tasks._safe_read_execution_output(self.settings, str(link)), "safe content")
        link.unlink()
        os.symlink(outside_file, link)
        self.assertIsNone(scoped_tasks._safe_read_execution_output(self.settings, str(link)))

    def test_empty_file_preview_is_cached(self) -> None:
        out_file = self.evidence_dir / "exec-empty.txt"
        out_file.write_text("", encoding="utf-8")
        real_read_text = Path.read_text
        reads = 0

        def counting_read_text(path_obj: Path, *args, **kwargs):
            nonlocal reads
            if path_obj.name == "exec-empty.txt":
                reads += 1
            return real_read_text(path_obj, *args, **kwargs)

        with patch.object(Path, "read_text", new=counting_read_text):
            first = scoped_tasks._safe_read_execution_output(self.settings, str(out_file))
            second = scoped_tasks._safe_read_execution_output(self.settings, str(out_file))

        self.assertEqual(reads, 1)
        self.assertEqual(first, "")
        self.assertEqual(second, "")

    def test_cache_is_bounded(self) -> None:
        for idx in range(scoped_tasks._EXEC_PREVIEW_CACHE_MAX + 20):
            f = self.evidence_dir / f"exec-{idx}.txt"
            f.write_text(f"out-{idx}", encoding="utf-8")
            self.assertEqual(scoped_tasks._safe_read_execution_output(self.settings, str(f)), f"out-{idx}")
        with scoped_tasks._EXEC_PREVIEW_CACHE_LOCK:
            self.assertEqual(len(scoped_tasks._EXEC_PREVIEW_CACHE), scoped_tasks._EXEC_PREVIEW_CACHE_MAX)


if __name__ == "__main__":
    unittest.main()
