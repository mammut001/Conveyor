"""Acceptance is computed once per task inside the evaluator evidence excerpt.

A None snapshot is rechecked inside summary() when a record exists, so the
excerpt's summary and acceptance lines stay in agreement. The text must match
an independent lookup for a passing, failing, stale, or raising acceptance.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from conveyor.agents import agent_supervisor as ags
from conveyor.agents.supervisor.goals import prompts
from conveyor.agents.supervisor.runtime import tasks as runtime_tasks
from conveyor.core.config import Settings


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
        conveyor_web_token="tok-prompt-acceptance-0123456789abcdef",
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
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Prompt Acceptance"], check=True)
    (repo_dir / "README.md").write_text("# Prompt Acceptance Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _excerpt_without_reuse(settings: Any, task_id: str) -> str:
    """Old excerpt: summary and the acceptance block each call effective_acceptance."""
    parts: list[str] = []
    try:
        summary_text = ags.summary(settings, task_id)
        if summary_text:
            parts.append(f"任务摘要:\n{summary_text}")
    except Exception:
        pass
    try:
        task = ags.get_task(settings, task_id) or {}
        meta = task.get("metadata") or {}
        if meta.get("changed_files"):
            parts.append("改动文件: " + ", ".join(str(f) for f in list(meta["changed_files"])[:30]))
        if task.get("error"):
            parts.append(f"任务错误: {task['error']}")
    except Exception:
        pass
    try:
        acc = ags.effective_acceptance(settings, task_id)
        stale = acc is None
        if stale:
            acc = ags.latest_acceptance(settings, task_id)
        if isinstance(acc, dict):
            issues = acc.get("issues")
            if issues is None and isinstance(acc.get("issues_json"), str):
                try:
                    decoded = json.loads(acc["issues_json"])
                    issues = decoded if isinstance(decoded, list) else []
                except Exception:
                    issues = []
            if not isinstance(issues, list):
                issues = []
            passed = bool(acc.get("passed"))
            parts.append(
                ("验收已失效，历史结果: " if stale else "验收: ")
                + ("通过" if passed else "未通过")
                + (f"；问题: {'; '.join(str(i) for i in issues)}" if issues else "")
            )
    except Exception:
        pass
    try:
        handoffs = ags.list_handoffs(settings, task_id)
        reviewer_notes = [
            str(h.get("summary") or "")
            for h in handoffs[-6:]
            if str(h.get("to_role") or "") in ("reviewer", "user", "implementer")
        ]
        reviewer_notes = [n for n in reviewer_notes if n]
        if reviewer_notes:
            parts.append("最近的交接/评审记录:\n" + "\n".join(f"- {n}" for n in reviewer_notes))
    except Exception:
        pass
    return prompts._bounded("\n\n".join(parts))


class TestEvaluatorPromptAcceptanceReuse(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root)
        self.repo = self.root / "repo"
        self.sha = _init_git_repo(self.repo)
        task = ags.create_task(
            self.settings,
            goal="ship the feature",
            repo_path=str(self.repo),
            worktree_path=str(self.repo),
            branch="main",
            base_sha=self.sha,
        )
        task = ags.transition(
            self.settings,
            task["id"],
            "analyzing",
            stage="analysis",
            current_sha=self.sha,
            error="boom-evidence",
            metadata={"changed_files": ["src/app.py"]},
        )
        self.tid = task["id"]
        ags.record_handoff(
            self.settings,
            self.tid,
            from_role="implementer",
            to_role="reviewer",
            summary="review-note",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _accept(self, *, passed: bool, issues: list[str] | None = None) -> None:
        ags.record_acceptance(
            self.settings,
            self.tid,
            sha=self.sha,
            passed=passed,
            issues=issues,
            evidence="evidence",
        )

    def _reused_excerpt(self) -> tuple[str, int]:
        calls = 0
        real = runtime_tasks.effective_acceptance

        def counting(settings: Any, task_id: str) -> Any:
            nonlocal calls
            calls += 1
            return real(settings, task_id)

        with patch.object(runtime_tasks, "effective_acceptance", counting), \
             patch.object(ags, "effective_acceptance", counting):
            text = prompts._task_evidence_excerpt(self.settings, self.tid)
        return text, calls

    def _assert_same_text_one_lookup(
        self, text: str, calls: int, plain: str, *, expected_calls: int = 1,
    ) -> None:
        self.assertEqual(text, plain)
        self.assertEqual(calls, expected_calls)
        self.assertIn("改动文件: src/app.py", text)
        self.assertIn("任务错误: boom-evidence", text)
        self.assertIn("review-note", text)

    def test_passed_acceptance_is_reused(self) -> None:
        self._accept(passed=True)
        plain = _excerpt_without_reuse(self.settings, self.tid)
        text, calls = self._reused_excerpt()
        self._assert_same_text_one_lookup(text, calls, plain)
        self.assertIn(f"验收: 通过 @ {self.sha}", text)
        self.assertIn("验收: 通过", text)
        self.assertNotIn("未通过", text)

    def test_failed_acceptance_is_reused(self) -> None:
        self._accept(passed=False, issues=["missing test"])
        plain = _excerpt_without_reuse(self.settings, self.tid)
        text, calls = self._reused_excerpt()
        self._assert_same_text_one_lookup(text, calls, plain)
        self.assertIn(f"验收: 未通过 @ {self.sha}", text)
        self.assertIn("验收: 未通过；问题: missing test", text)

    def test_stale_acceptance_is_reused(self) -> None:
        self._accept(passed=True)
        (self.repo / "README.md").write_text("# Changed content\n", encoding="utf-8")
        plain = _excerpt_without_reuse(self.settings, self.tid)
        text, calls = self._reused_excerpt()
        # Snapshot plus summary()'s recheck before it keeps the stale wording.
        self._assert_same_text_one_lookup(text, calls, plain, expected_calls=2)
        self.assertIn("验收: 已失效（目标内容变化或未执行算子验证），需重新验证", text)
        self.assertIn("验收已失效，历史结果: 通过", text)
        self.assertNotIn(f"验收: 通过 @ {self.sha}", text)

    def test_pass_recorded_in_the_gap_does_not_contradict(self) -> None:
        real_effective = runtime_tasks.effective_acceptance
        real_latest = runtime_tasks.latest_acceptance
        state = {"snapshotted": False, "recorded": False}

        def effective(settings: Any, task_id: str) -> Any:
            result = real_effective(settings, task_id)
            state["snapshotted"] = True
            return result

        def latest(settings: Any, task_id: str) -> Any:
            row = real_latest(settings, task_id)
            if state["snapshotted"] and not state["recorded"] and row is None:
                state["recorded"] = True
                ags.record_acceptance(
                    self.settings,
                    self.tid,
                    sha=self.sha,
                    passed=True,
                    evidence="evidence",
                )
                return real_latest(settings, task_id)
            return row

        with patch.object(runtime_tasks, "effective_acceptance", side_effect=effective), \
             patch.object(ags, "effective_acceptance", side_effect=effective), \
             patch.object(runtime_tasks, "latest_acceptance", side_effect=latest), \
             patch.object(ags, "latest_acceptance", side_effect=latest):
            text = prompts._task_evidence_excerpt(self.settings, self.tid)
        self.assertIn(f"验收: 通过 @ {self.sha}", text)
        self.assertIn("验收: 通过", text)
        self.assertNotIn("已失效", text)

    def test_raising_acceptance_skips_summary_and_acceptance(self) -> None:
        self._accept(passed=True)
        calls = 0

        def raising(settings: Any, task_id: str) -> Any:
            nonlocal calls
            calls += 1
            raise RuntimeError("acceptance lookup failed")

        with patch.object(runtime_tasks, "effective_acceptance", raising), \
             patch.object(ags, "effective_acceptance", raising):
            text = prompts._task_evidence_excerpt(self.settings, self.tid)
            reused_calls = calls
            plain = _excerpt_without_reuse(self.settings, self.tid)
        self._assert_same_text_one_lookup(text, reused_calls, plain)
        self.assertNotIn("任务摘要", text)
        self.assertNotIn("验收", text)
        self.assertIn("最近的交接/评审记录", text)
