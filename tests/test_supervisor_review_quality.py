"""Tests for G1: deterministic diff leak scanner, reviewer prompt quality rules, and review flow."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from conveyor.agents import agent_supervisor as ags
from conveyor.core.config import Settings


def _make_settings(
    tmp: Path,
    *,
    validation_commands: tuple[tuple[str, tuple[str, ...]], ...] = (),
) -> Settings:
    return Settings(
        telegram_bot_token="",
        telegram_allowed_user_id=0,
        codex_workspace_root=tmp,
        codex_bin="codex",
        codex_task_root=tmp / "tasks",
        codex_model=None,
        codex_timeout_seconds=60,
        telegram_progress_seconds=3,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=tmp / "memory",
        user_timezone="UTC",
        agent_supervisor_enabled=True,
        agent_supervisor_analyst_executor="fake",
        agent_supervisor_implementer_executor="fake",
        agent_supervisor_reviewer_executor="fake",
        agent_supervisor_task_timeout_seconds=30,
        agent_supervisor_validation_commands=validation_commands,
        agent_supervisor_validation_timeout_seconds=15,
    )


def _git(*argv: str, cwd: Path) -> str:
    res = subprocess.run(["git", *argv], cwd=str(cwd), capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"git {argv} failed: {res.stderr[:300]}")
    return (res.stdout or "").strip()


def _make_repo_and_worktree(tmp: Path) -> tuple[Path, Path, str]:
    repo = tmp / "projects" / "demo-repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("config", "user.email", "g1@test.local", cwd=repo)
    _git("config", "user.name", "G1 Test", cwd=repo)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git("add", "README.md", cwd=repo)
    _git("commit", "-qm", "initial", cwd=repo)
    head = _git("rev-parse", "HEAD", cwd=repo)
    wt = tmp / "tasks" / "worktrees" / "supervisor" / "sup-g1"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git("worktree", "add", "--detach", str(wt), head, cwd=repo)
    return repo, wt, head


class _LeakFlowExecutor:
    """Scripted executor tracking role calls; supports failing round 0 via leak then fixing in round 1."""

    def __init__(
        self,
        worktree: Path,
        *,
        fix_on_repair: bool = False,
        leak_line: str = "仓库路径：/srv/conveyor/projects/qa-live-1115\n",
        untracked_only: bool = False,
    ) -> None:
        self.worktree = worktree
        self.fix_on_repair = fix_on_repair
        self.leak_line = leak_line
        self.untracked_only = untracked_only
        self.calls: list[str] = []
        self.impl_prompts: list[str] = []
        self._impl_count = 0

    def available(self) -> tuple[bool, str]:
        return True, "ok"

    async def run(self, *, role: ags.RoleConfig, prompt: str, worktree_path: str, timeout_seconds: int) -> ags.ExecutionResult:
        self.calls.append(role.name)
        now = ags._utc_now()
        if role.name == "coordinator":
            return ags.ExecutionResult(
                success=True,
                output="Refine README intro task",
                started_at=now,
                finished_at=now,
                execution_id="exec-coord",
            )
        if role.name == "analyst":
            return ags.ExecutionResult(
                success=True,
                output="Add intro to README.md",
                started_at=now,
                finished_at=now,
                execution_id="exec-analyst",
            )
        if role.name == "implementer":
            self.impl_prompts.append(prompt)
            self._impl_count += 1
            if self._impl_count == 1 or not self.fix_on_repair:
                if self.untracked_only:
                    (self.worktree / "INTRO.md").write_text(self.leak_line, encoding="utf-8")
                else:
                    (self.worktree / "README.md").write_text(
                        "# Demo\n\n项目简介。\n" + self.leak_line,
                        encoding="utf-8",
                    )
                    _git("add", "README.md", cwd=self.worktree)
                    _git("commit", "-qm", "round 1 with leak", cwd=self.worktree)
            else:
                (self.worktree / "README.md").write_text("# Demo\n\n项目简介。\n", encoding="utf-8")
                _git("add", "README.md", cwd=self.worktree)
                _git("commit", "-qm", "round 2 fixed", cwd=self.worktree)
            ident = ags.target_identity(str(self.worktree))
            return ags.ExecutionResult(
                success=True,
                output="Updated README.md",
                started_at=now,
                finished_at=now,
                sha=ident["sha"],
                fingerprint=ident["fingerprint"],
                execution_id=f"exec-impl-{self._impl_count}",
            )
        if role.name == "reviewer":
            cur_sha, target_fp = "", ""
            for ln in prompt.splitlines():
                if ln.startswith("Current SHA: "):
                    cur_sha = ln.split("Current SHA: ", 1)[1].strip()
                elif ln.startswith("Target fingerprint: "):
                    target_fp = ln.split("Target fingerprint: ", 1)[1].strip()
            ident = ags.target_identity(str(self.worktree))
            verdict = {
                "passed": True,
                "target_sha": cur_sha or ident["sha"],
                "target_fingerprint": target_fp or ident["fingerprint"],
                "issues": [],
                "checks": [
                    {
                        "name": "readme-check",
                        "command": "cat README.md",
                        "passed": True,
                        "output": "clean",
                    }
                ],
                "summary": "内容清晰且无泄露。",
            }
            return ags.ExecutionResult(
                success=True,
                output=json.dumps(verdict, ensure_ascii=False),
                started_at=now,
                finished_at=now,
                sha=ident["sha"],
                fingerprint=ident["fingerprint"],
                execution_id="exec-rev",
            )
        raise AssertionError(f"unexpected role {role.name}")

    async def cancel(self, execution_id: str) -> bool:
        return False


class DiffLeakScannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-g1-scan-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.settings = _make_settings(self.tmp)
        self.repo_path = str(self.tmp / "repos" / "my-project")
        self.wt_path = str(self.tmp / "tasks" / "worktrees" / "supervisor" / "sup-abc123")

    def test_hits_for_internal_paths_roots_hostname_and_tokens(self) -> None:
        fake_gh = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        fake_sk = "sk-abcdefghijklmnopqrstuvwxyz0123456789"
        fake_assign = 'api_key = "super-secret-value-9876"'
        host = "prod-conveyor-vps-01"
        mem_root = str(self.settings.codex_memory_root)
        task_root = str(self.settings.codex_task_root)
        proj_root = str(self.settings.codex_task_root / "projects")
        diff = "\n".join([
            "diff --git a/README.md b/README.md",
            "--- a/README.md",
            "+++ b/README.md",
            "@@ -10,1 +10,9 @@",
            " context line 10",
            f"+worktree: {self.wt_path}",
            f"+repo: {self.repo_path}",
            "+srv: /srv/conveyor/projects/qa-live-1115",
            f"+mem: {mem_root}/agent_memory.db",
            f"+task: {task_root}/state.db",
            f"+proj: {proj_root}/app-1",
            f"+host: {host}",
            f"+gh: {fake_gh}",
            f"+openai: {fake_sk}",
            f"+cfg: {fake_assign}",
        ])
        issues = ags.scan_diff_for_leaks(
            diff,
            worktree_path=self.wt_path,
            repo_path=self.repo_path,
            settings=self.settings,
            hostname=host,
            goal="给 README 加一段项目介绍",
        )
        # Lines 11..20 -> 10 added lines, each should produce one hit.
        self.assertEqual(len(issues), 10, issues)
        self.assertIn("README.md 第 11 行", issues[0])
        self.assertIn(self.wt_path, issues[0])
        self.assertIn("README.md 第 12 行", issues[1])
        self.assertIn(self.repo_path, issues[1])
        self.assertIn("README.md 第 13 行", issues[2])
        self.assertIn("/srv/conveyor/…", issues[2])
        self.assertIn("README.md 第 14 行", issues[3])
        self.assertIn("README.md 第 15 行", issues[4])
        self.assertIn("README.md 第 16 行", issues[5])
        self.assertIn("README.md 第 17 行", issues[6])
        self.assertIn(host, issues[6])
        self.assertIn("README.md 第 18 行", issues[7])
        self.assertIn("README.md 第 19 行", issues[8])
        self.assertIn("README.md 第 20 行", issues[9])

        joined = "\n".join(issues)
        self.assertNotIn(fake_gh, joined)
        self.assertNotIn(fake_sk, joined)
        self.assertNotIn("super-secret-value-9876", joined)

    def test_socket_gethostname_used_by_default(self) -> None:
        diff = "\n".join([
            "diff --git a/docs/info.md b/docs/info.md",
            "--- /dev/null",
            "+++ b/docs/info.md",
            "@@ -0,0 +1,1 @@",
            "+deployed on mock-box-77",
        ])
        with patch("conveyor.agents.supervisor.runtime.leak_scan.socket.gethostname", return_value="mock-box-77"):
            issues = ags.scan_diff_for_leaks(diff, hostname=None, goal="update docs")
        self.assertEqual(len(issues), 1)
        self.assertIn("docs/info.md 第 1 行", issues[0])
        self.assertIn("mock-box-77", issues[0])

    def test_allows_path_when_present_in_goal_text_only_for_that_path(self) -> None:
        diff = "\n".join([
            "diff --git a/README.md b/README.md",
            "--- a/README.md",
            "+++ b/README.md",
            "@@ -1,0 +1,2 @@",
            "+允许的路径：/srv/conveyor/projects/allowed-demo",
            "+偷渡的路径：/srv/conveyor/worktrees/supervisor/sup-999",
        ])
        issues = ags.scan_diff_for_leaks(
            diff,
            goal="在 README 里说明项目位于 /srv/conveyor/projects/allowed-demo",
            hostname="",
        )
        self.assertEqual(len(issues), 1, issues)
        self.assertIn("README.md 第 2 行", issues[0])
        self.assertIn("/srv/conveyor/…", issues[0])

    def test_ignores_removed_lines_and_git_internal_files(self) -> None:
        diff = "\n".join([
            "diff --git a/.git/config b/.git/config",
            "--- a/.git/config",
            "+++ b/.git/config",
            "@@ -1,0 +1,2 @@",
            f"+worktree = {self.wt_path}",
            "+token = ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
            "diff --git a/README.md b/README.md",
            "--- a/README.md",
            "+++ b/README.md",
            "@@ -5,3 +5,2 @@",
            f"-old path: {self.repo_path}",
            "-old secret: sk-abcdefghijklmnopqrstuvwxyz0123456789",
            "+clean documentation line",
        ])
        issues = ags.scan_diff_for_leaks(
            diff,
            worktree_path=self.wt_path,
            repo_path=self.repo_path,
            settings=self.settings,
            hostname="host-99",
            goal="clean up README",
        )
        self.assertEqual(issues, [])


class ReviewerPromptAndFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-g1-flow-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo, self.wt, self.head = _make_repo_and_worktree(self.tmp)
        self._active_executor: _LeakFlowExecutor = _LeakFlowExecutor(self.wt)
        from tests.supervisor_patch_helpers import patch_get_executor
        self._executor_patch = patch_get_executor(lambda _settings, _name: self._active_executor)
        self._executor_patch.start()
        self.addCleanup(self._executor_patch.stop)

    def test_reviewer_prompt_includes_server_date_and_quality_rules(self) -> None:
        ident = ags.target_identity(str(self.wt))
        today_str = datetime.now().strftime("%Y-%m-%d")
        prompt = ags.build_reviewer_prompt(
            goal="给 README 加一段项目介绍",
            worktree_path=str(self.wt),
            base_sha=self.head,
            current_sha=ident["sha"],
            fingerprint=ident["fingerprint"],
            analysis_plan="Update README",
            implementer_summary="Updated README",
            acceptance_criteria="README accurate",
        )
        self.assertIn(f"Today is {today_str} (server date). Dates written into files must not contradict it.", prompt)
        self.assertIn("Content-quality rule:", prompt)
        self.assertIn("Usefulness rule:", prompt)
        self.assertIn("does not move the stated goal forward", prompt)

    def test_reviewer_prompt_order_and_content(self) -> None:
        ident = ags.target_identity(str(self.wt))
        goal = "给 README 加一段项目介绍"
        notes = "Project notes"
        prompt = ags.build_reviewer_prompt(
            goal=goal,
            worktree_path=str(self.wt),
            base_sha=self.head,
            current_sha=ident["sha"],
            fingerprint=ident["fingerprint"],
            analysis_plan="Update README",
            implementer_summary="Updated README",
            acceptance_criteria="README accurate",
            project_notes=notes,
        )

        # 1. Goal present
        self.assertIn(f"Goal: {goal}", prompt)

        # 2. First occurrence of current SHA comes after Goal
        goal_idx = prompt.find(f"Goal: {goal}")
        sha_idx = prompt.find(ident["sha"])
        self.assertTrue(sha_idx > goal_idx, f"Real SHA should appear after Goal. Goal: {goal_idx}, SHA: {sha_idx}")

        # 3. Notes appear before Goal
        notes_idx = prompt.find(notes)
        self.assertTrue(notes_idx < goal_idx, f"Notes should appear before Goal. Notes: {notes_idx}, Goal: {goal_idx}")

        # 4. Final schema contains the real sha
        final_part = prompt.split("\n\n")[-1]
        self.assertIn(f'"target_sha": "{ident["sha"]}"', final_part)
        self.assertIn(f'"target_fingerprint": "{ident["fingerprint"]}"', final_part)


    def test_leak_fails_round_without_calling_model_reviewer_then_repairs(self) -> None:
        val_cmd = ("check-readme", (sys.executable, "-c", "import pathlib; assert pathlib.Path('README.md').is_file()"))
        settings = _make_settings(self.tmp, validation_commands=(val_cmd,))
        executor = _LeakFlowExecutor(self.wt, fix_on_repair=True)
        self._active_executor = executor
        task = ags.create_task(
            settings,
            goal="给 README 加一段项目介绍",
            repo_path=str(self.repo),
            worktree_path=str(self.wt),
            base_sha=self.head,
        )
        ags.queue_task(settings, task["id"], worktree_path=str(self.wt))
        ags.claim_task(settings)
        final = asyncio.run(ags.run_supervisor_flow(settings, task["id"], max_repairs=1))

        self.assertEqual(final["state"], "completed")
        self.assertEqual(final["repair_round"], 1)
        # Round 0 leaked -> reviewer was NOT called; round 1 repaired -> reviewer called once.
        self.assertEqual(executor.calls, ["coordinator", "analyst", "implementer", "implementer", "reviewer"])
        self.assertIn("写进了服务器内部路径 /srv/conveyor/…", executor.impl_prompts[1])

        acc = ags.effective_acceptance(settings, task["id"])
        self.assertIsNotNone(acc)
        self.assertTrue(acc["passed"])
        self.assertEqual(acc["evidence_source"], "operator_validation+independent_review")
        self.assertTrue(acc["provenance_verified"])

    def test_leak_without_repair_budget_fails_without_calling_model_reviewer(self) -> None:
        settings = _make_settings(self.tmp, validation_commands=())
        executor = _LeakFlowExecutor(self.wt, fix_on_repair=False, untracked_only=True)
        self._active_executor = executor
        task = ags.create_task(
            settings,
            goal="给 README 加一段项目介绍",
            repo_path=str(self.repo),
            worktree_path=str(self.wt),
            base_sha=self.head,
        )
        ags.queue_task(settings, task["id"], worktree_path=str(self.wt))
        ags.claim_task(settings)
        final = asyncio.run(ags.run_supervisor_flow(settings, task["id"], max_repairs=0))

        self.assertEqual(final["state"], "failed")
        self.assertEqual(final["stage"], "repair_limit_exceeded")
        # Model reviewer was never invoked because deterministic leak check caught the untracked file leak.
        self.assertEqual(executor.calls, ["coordinator", "analyst", "implementer"])
        acc = ags.latest_acceptance(settings, task["id"])
        self.assertIsNotNone(acc)
        self.assertFalse(acc["passed"])
        self.assertTrue(any("INTRO.md 第 1 行写进了服务器内部路径 /srv/conveyor/…" in msg for msg in acc["issues"]))


class FlowOffloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-flow-offload-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo, self.wt, self.head = _make_repo_and_worktree(self.tmp)
        self._val_cmd = (
            "check-readme",
            (sys.executable, "-c", "import pathlib; assert pathlib.Path('README.md').is_file()"),
        )
        self._active_executor: _LeakFlowExecutor = _LeakFlowExecutor(self.wt, leak_line="clean intro\n")
        from tests.supervisor_patch_helpers import patch_get_executor
        self._executor_patch = patch_get_executor(lambda _settings, _name: self._active_executor)
        self._executor_patch.start()
        self.addCleanup(self._executor_patch.stop)

    def _queue_and_claim(self, settings: Settings) -> dict:
        task = ags.create_task(
            settings,
            goal="给 README 加一段项目介绍",
            repo_path=str(self.repo),
            worktree_path=str(self.wt),
            base_sha=self.head,
        )
        ags.queue_task(settings, task["id"], worktree_path=str(self.wt))
        ags.claim_task(settings)
        return task

    @staticmethod
    async def _run_flow_probing_loop(coro, loop_alive: threading.Event, loop_threads: list[int]) -> dict:
        loop_threads.append(threading.get_ident())

        async def _mark_loop_alive() -> None:
            loop_alive.set()

        probe = asyncio.create_task(_mark_loop_alive())
        try:
            return await coro
        finally:
            await probe

    @staticmethod
    def _lock_held(settings: Settings, worktree_path: str, task_id: str) -> bool:
        from conveyor.agents.supervisor.runtime.store import _connect_ro

        conn = _connect_ro(settings)
        try:
            row = conn.execute(
                "SELECT 1 FROM supervisor_locks WHERE worktree_path = ? AND task_id = ?",
                (str(Path(worktree_path).resolve()), task_id),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def test_slow_target_identity_does_not_stall_event_loop(self) -> None:
        settings = _make_settings(self.tmp, validation_commands=(self._val_cmd,))
        task = self._queue_and_claim(settings)
        real_identity = ags.target_identity
        loop_alive = threading.Event()
        loop_threads: list[int] = []
        ran_on: list[int] = []
        saw_loop_alive: list[bool] = []

        def slow_identity(wp: str) -> dict[str, str]:
            ran_on.append(threading.get_ident())
            saw_loop_alive.append(loop_alive.wait(10))
            return real_identity(wp)

        with patch("conveyor.agents.supervisor.runtime.flow.target_identity", side_effect=slow_identity):
            final = asyncio.run(
                self._run_flow_probing_loop(
                    ags.run_supervisor_flow(settings, task["id"], max_repairs=0), loop_alive, loop_threads
                )
            )

        self.assertEqual(final["state"], "completed")
        self.assertGreaterEqual(len(ran_on), 4)
        self.assertNotIn(loop_threads[0], ran_on)
        self.assertEqual(saw_loop_alive, [True] * len(ran_on), "event loop did not run during target_identity")

    def test_slow_scan_diff_for_leaks_does_not_stall_event_loop(self) -> None:
        settings = _make_settings(self.tmp, validation_commands=(self._val_cmd,))
        task = self._queue_and_claim(settings)
        real_scan = ags.scan_diff_for_leaks
        loop_alive = threading.Event()
        loop_threads: list[int] = []
        ran_on: list[int] = []
        saw_loop_alive: list[bool] = []

        def slow_scan(*args, **kwargs):
            ran_on.append(threading.get_ident())
            saw_loop_alive.append(loop_alive.wait(10))
            return real_scan(*args, **kwargs)

        with patch("conveyor.agents.supervisor.runtime.flow.scan_diff_for_leaks", side_effect=slow_scan):
            final = asyncio.run(
                self._run_flow_probing_loop(
                    ags.run_supervisor_flow(settings, task["id"], max_repairs=0), loop_alive, loop_threads
                )
            )

        self.assertEqual(final["state"], "completed")
        self.assertEqual(len(ran_on), 1)
        self.assertNotIn(loop_threads[0], ran_on)
        self.assertEqual(saw_loop_alive, [True], "event loop did not run during scan_diff_for_leaks")

    def test_cancel_during_target_identity_waits_for_thread_before_releasing_lock(self) -> None:
        settings = _make_settings(self.tmp, validation_commands=(self._val_cmd,))
        task = self._queue_and_claim(settings)
        real_identity = ags.target_identity
        real_release = ags.release_worktree_lock
        entered = threading.Event()
        release = threading.Event()
        events: list[str] = []

        def blocking_identity(wp: str) -> dict[str, str]:
            entered.set()
            release.wait(timeout=2.0)
            res = real_identity(wp)
            events.append("thread_finished")
            return res

        def tracking_release(s, wp: str, tid: str | None = None) -> bool:
            events.append("lock_released")
            return real_release(s, wp, tid)

        async def _drive() -> None:
            flow_task = asyncio.create_task(ags.run_supervisor_flow(settings, task["id"], max_repairs=0))
            self.assertTrue(await asyncio.to_thread(entered.wait, 2.0))
            self.assertTrue(self._lock_held(settings, str(self.wt), task["id"]))

            flow_task.cancel()
            await asyncio.sleep(0.1)
            self.assertFalse(flow_task.done())
            self.assertTrue(self._lock_held(settings, str(self.wt), task["id"]))
            self.assertNotIn("lock_released", events)

            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await flow_task

        with (
            patch("conveyor.agents.supervisor.runtime.flow.target_identity", side_effect=blocking_identity),
            patch("conveyor.agents.supervisor.runtime.flow.release_worktree_lock", side_effect=tracking_release),
        ):
            asyncio.run(_drive())

        self.assertEqual(ags.get_task(settings, task["id"])["state"], "cancelled")
        self.assertFalse(self._lock_held(settings, str(self.wt), task["id"]))
        self.assertEqual(events, ["thread_finished", "lock_released"])

    def test_file_changed_during_review_still_fails_worktree_mutated(self) -> None:
        settings = _make_settings(self.tmp, validation_commands=(self._val_cmd,))
        inner = _LeakFlowExecutor(self.wt, leak_line="clean intro\n")

        class _MutatingReviewerExecutor(_LeakFlowExecutor):
            async def run(self, *, role: ags.RoleConfig, prompt: str, worktree_path: str, timeout_seconds: int) -> ags.ExecutionResult:
                res = await inner.run(
                    role=role, prompt=prompt, worktree_path=worktree_path, timeout_seconds=timeout_seconds
                )
                if role.name == "reviewer":
                    (self.worktree / "mutated.txt").write_text("tampered\n", encoding="utf-8")
                return res

        self._active_executor = _MutatingReviewerExecutor(self.wt, leak_line="clean intro\n")
        task = self._queue_and_claim(settings)
        final = asyncio.run(ags.run_supervisor_flow(settings, task["id"], max_repairs=0))

        self.assertEqual(final["state"], "failed")
        self.assertEqual((final.get("metadata") or {}).get("error_kind"), "worktree_mutated")
        self.assertIn("code changed during review", final["error"])

    def test_cancel_during_final_identity_check_does_not_complete(self) -> None:
        settings = _make_settings(self.tmp, validation_commands=(self._val_cmd,))
        task = self._queue_and_claim(settings)
        real_identity = ags.target_identity
        cancelled_during_final = False

        def cancel_on_final_identity(wp: str) -> dict[str, str]:
            nonlocal cancelled_during_final
            acc = ags.latest_acceptance(settings, task["id"])
            if acc and acc.get("passed") is True and not cancelled_during_final:
                cancelled_during_final = True
                ags.cancel_task(settings, task["id"], reason="cancel during final identity check")
            return real_identity(wp)

        with patch("conveyor.agents.supervisor.runtime.flow.target_identity", side_effect=cancel_on_final_identity):
            final = asyncio.run(ags.run_supervisor_flow(settings, task["id"], max_repairs=0))

        self.assertTrue(cancelled_during_final)
        self.assertEqual(final["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
