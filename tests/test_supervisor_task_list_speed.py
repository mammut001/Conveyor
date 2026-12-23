"""Regression tests for supervisor claim_task pre-check and scoped task list path memoization."""
from __future__ import annotations

import inspect
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("CONVEYOR_AGENT_SUPERVISOR_ENABLED", "true")

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as sup_svc
from conveyor.agents.supervisor.runtime import store as runtime_store
from conveyor.agents.supervisor.runtime import tasks as runtime_tasks
from conveyor.agents.supervisor.service import repositories as svc_repos
from conveyor.agents.supervisor.service import scoped_tasks as svc_scoped
from conveyor.core.config import Settings
from tests.supervisor_patch_helpers import patch_get_executor


def _make_settings(tmp: Path) -> Settings:
    workspace = tmp / "workspace"
    task_root = tmp / "tasks"
    mem_root = tmp / "memory"
    for d in (workspace, task_root, mem_root):
        d.mkdir(parents=True, exist_ok=True)
    return Settings(
        telegram_bot_token="",
        telegram_allowed_user_id=0,
        codex_workspace_root=workspace,
        codex_bin="/bin/echo",
        codex_task_root=task_root,
        codex_model=None,
        codex_timeout_seconds=30,
        telegram_progress_seconds=3,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=mem_root,
        user_timezone="UTC",
        agent_supervisor_enabled=True,
    )


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@t.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "t"], check=True)
    (repo_dir / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-qm", "init"], check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class ClaimTaskIdlePrecheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = _make_settings(self.tmp)
        self.repo = self.tmp / "repo"
        self.head = _init_git_repo(self.repo)
        self.wt = self.settings.codex_task_root / "wt"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "--detach", str(self.wt), self.head],
            check=True,
            capture_output=True,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_idle_claim_task_skips_write_lock_and_identity_calls(self) -> None:
        # Ensure DB and schema exist with one non-queued task.
        ags.create_task(self.settings, goal="not queued", repo_path=str(self.repo), base_sha=self.head)
        db_path = runtime_store._db_path(self.settings)

        writer = sqlite3.connect(str(db_path), timeout=1.0, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            owner_calls = 0
            ident_calls = 0
            real_owner = runtime_tasks.runtime_owner_id
            real_ident = runtime_tasks._process_identity

            def count_owner() -> str:
                nonlocal owner_calls
                owner_calls += 1
                return real_owner()

            def count_ident(pid: int) -> str | None:
                nonlocal ident_calls
                ident_calls += 1
                return real_ident(pid)

            with (
                patch.object(runtime_tasks, "runtime_owner_id", side_effect=count_owner),
                patch.object(runtime_tasks, "_process_identity", side_effect=count_ident),
            ):
                t0 = time.monotonic()
                claimed = ags.claim_task(self.settings)
                elapsed = time.monotonic() - t0
        finally:
            writer.execute("ROLLBACK")
            writer.close()

        self.assertIsNone(claimed)
        self.assertLess(elapsed, 0.5)
        self.assertEqual(owner_calls, 0)
        self.assertEqual(ident_calls, 0)

    def test_idle_claim_task_ignores_uncommitted_queued_row(self) -> None:
        ags.create_task(self.settings, goal="seed", repo_path=str(self.repo), base_sha=self.head)
        db_path = runtime_store._db_path(self.settings)

        writer = sqlite3.connect(str(db_path), timeout=1.0, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                """INSERT INTO supervisor_tasks
                   (id, goal, repo_path, worktree_path, branch, base_sha, current_sha,
                    state, stage, coordinator_model, analyst_model, implementer_executor,
                    reviewer_model, repair_round, max_repair_rounds, created_at, updated_at, metadata_json)
                   VALUES ('sup-uncommitted','g',?,?,'','','','queued','queued','','','','',0,1,'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00','{}')""",
                (str(self.repo), str(self.wt)),
            )
            t0 = time.monotonic()
            claimed = ags.claim_task(self.settings)
            elapsed = time.monotonic() - t0
        finally:
            writer.execute("ROLLBACK")
            writer.close()

        self.assertIsNone(claimed)
        self.assertLess(elapsed, 0.5)

    def test_claim_task_claims_queued_task_after_precheck(self) -> None:
        task = ags.create_task(self.settings, goal="run me", repo_path=str(self.repo), base_sha=self.head)
        # Keep queue_task independent of which agent CLIs are installed locally.
        stub = SimpleNamespace(available=lambda: (True, "ok"))
        with patch_get_executor(lambda _settings, _name: stub):
            ags.queue_task(self.settings, task["id"], worktree_path=str(self.wt))

        claimed = ags.claim_task(self.settings)
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed["id"], task["id"])
        self.assertEqual(claimed["state"], "dispatching")
        self.assertTrue(claimed["metadata"].get("flow_owner_id"))
        self.assertTrue(claimed["metadata"].get("flow_owner_identity"))

        self.assertIsNone(ags.claim_task(self.settings))


class ScopedTaskListPathMemoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = _make_settings(self.tmp)
        self.repo_a = self.tmp / "repo_a"
        self.repo_b = self.tmp / "repo_b"
        self.head_a = _init_git_repo(self.repo_a)
        self.head_b = _init_git_repo(self.repo_b)
        self.reg_a, _ = svc_repos.register_repository(self.settings, path=str(self.repo_a), name="repo-a")
        self.reg_b, _ = svc_repos.register_repository(self.settings, path=str(self.repo_b), name="repo-b")
        self.repo_a_id = self.reg_a["id"]
        self.wt_a_id = self.reg_a["worktrees"][0]["id"]
        self.wt_a_path = self.reg_a["worktrees"][0]["path"]
        self.repo_b_id = self.reg_b["id"]
        self.wt_b_id = self.reg_b["worktrees"][0]["id"]
        self.wt_b_path = self.reg_b["worktrees"][0]["path"]

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _set_raw_paths(self, task_id: str, repo_path: str, worktree_path: str) -> None:
        conn = sqlite3.connect(str(runtime_store._db_path(self.settings)))
        try:
            with conn:
                conn.execute(
                    "UPDATE supervisor_tasks SET repo_path = ?, worktree_path = ? WHERE id = ?",
                    (repo_path, worktree_path, task_id),
                )
        finally:
            conn.close()

    def test_filtered_list_with_metadata_ids_makes_zero_canonical_path_calls(self) -> None:
        expected_ids: set[str] = set()
        for i in range(15):
            t = ags.create_task(
                self.settings,
                goal=f"task-{i}",
                repo_path=self.reg_a["path"],
                worktree_path=self.wt_a_path,
                base_sha=self.head_a,
                metadata={"repo_id": self.repo_a_id, "worktree_id": self.wt_a_id},
            )
            expected_ids.add(t["id"])

        real_canon = svc_scoped._canonical_internal_path
        calls: list[str] = []

        def spy_canon(raw: str) -> str:
            calls.append(raw)
            return real_canon(raw)

        with patch.object(svc_scoped, "_canonical_internal_path", side_effect=spy_canon):
            items = svc_scoped.list_scoped_tasks(
                self.settings,
                repo_id=self.repo_a_id,
                worktree_id=self.wt_a_id,
            )

        self.assertEqual({item["id"] for item in items}, expected_ids)
        self.assertEqual(calls, [])

    def test_list_memoizes_canonical_paths_and_matches_mixed_metadata(self) -> None:
        link_a = self.tmp / "link_a"
        link_a.symlink_to(self.repo_a)

        # (a) Both ids in metadata
        t_both = ags.create_task(
            self.settings,
            goal="both-ids",
            repo_path=self.reg_a["path"],
            worktree_path=self.wt_a_path,
            base_sha=self.head_a,
            metadata={"repo_id": self.repo_a_id, "worktree_id": self.wt_a_id},
        )
        # (b) Only repo_id in metadata, symlinked worktree path
        t_repo_only = ags.create_task(
            self.settings,
            goal="repo-only",
            repo_path=self.reg_a["path"],
            worktree_path=self.wt_a_path,
            base_sha=self.head_a,
            metadata={"repo_id": self.repo_a_id},
        )
        self._set_raw_paths(t_repo_only["id"], str(link_a), str(link_a))
        # (c) Neither id in metadata, repeated symlink path across many tasks
        no_id_tasks = []
        for i in range(10):
            t = ags.create_task(
                self.settings,
                goal=f"no-id-{i}",
                repo_path=self.reg_a["path"],
                worktree_path=self.wt_a_path,
                base_sha=self.head_a,
            )
            self._set_raw_paths(t["id"], str(link_a), str(link_a))
            no_id_tasks.append(t)
        # (d) Empty worktree_path, no ids
        t_empty_wt = ags.create_task(
            self.settings,
            goal="empty-wt",
            repo_path=self.reg_a["path"],
            base_sha=self.head_a,
        )
        self._set_raw_paths(t_empty_wt["id"], str(link_a), "")
        # (e) Different repo with ids
        ags.create_task(
            self.settings,
            goal="other-repo",
            repo_path=self.reg_b["path"],
            worktree_path=self.wt_b_path,
            base_sha=self.head_b,
            metadata={"repo_id": self.repo_b_id, "worktree_id": self.wt_b_id},
        )

        real_canon = svc_scoped._canonical_internal_path
        calls: list[str] = []

        def spy_canon(raw: str) -> str:
            calls.append(raw)
            return real_canon(raw)

        with patch.object(svc_scoped, "_canonical_internal_path", side_effect=spy_canon):
            filtered = svc_scoped.list_scoped_tasks(
                self.settings,
                repo_id=self.repo_a_id,
                worktree_id=self.wt_a_id,
            )

        expected_filtered_ids = {t_both["id"], t_repo_only["id"], *(t["id"] for t in no_id_tasks)}
        self.assertEqual({item["id"] for item in filtered}, expected_filtered_ids)
        for item in filtered:
            self.assertEqual(item["metadata"]["repo_id"], self.repo_a_id)
            self.assertEqual(item["metadata"]["worktree_id"], self.wt_a_id)
        # Only distinct raw paths resolved: str(link_a) and "".
        self.assertEqual(calls.count(str(link_a)), 1)
        self.assertEqual(calls.count(""), 1)
        self.assertEqual(len(calls), 2)

        # Unfiltered call still enriches repo_id for the empty-worktree task without re-resolving per row.
        calls.clear()
        with patch.object(svc_scoped, "_canonical_internal_path", side_effect=spy_canon):
            unfiltered = svc_scoped.list_scoped_tasks(self.settings)

        by_id = {item["id"]: item for item in unfiltered}
        self.assertEqual(by_id[t_empty_wt["id"]]["metadata"]["repo_id"], self.repo_a_id)
        self.assertNotIn("worktree_id", by_id[t_empty_wt["id"]]["metadata"])
        self.assertEqual(calls.count(str(link_a)), 1)
        self.assertEqual(calls.count(""), 1)
        self.assertEqual(len(calls), 2)

    def test_memo_is_request_local_when_symlink_changes_between_polls(self) -> None:
        link = self.tmp / "moving_link"
        link.symlink_to(self.repo_a)
        t = ags.create_task(self.settings, goal="moving", repo_path=self.reg_a["path"], base_sha=self.head_a)
        self._set_raw_paths(t["id"], str(link), str(link))

        first = svc_scoped.list_scoped_tasks(self.settings, repo_id=self.repo_a_id, worktree_id=self.wt_a_id)
        self.assertEqual([item["id"] for item in first], [t["id"]])
        self.assertEqual(first[0]["metadata"]["repo_id"], self.repo_a_id)

        link.unlink()
        link.symlink_to(self.repo_b)

        second_a = svc_scoped.list_scoped_tasks(self.settings, repo_id=self.repo_a_id, worktree_id=self.wt_a_id)
        second_b = svc_scoped.list_scoped_tasks(self.settings, repo_id=self.repo_b_id, worktree_id=self.wt_b_id)
        self.assertEqual(second_a, [])
        self.assertEqual([item["id"] for item in second_b], [t["id"]])
        self.assertEqual(second_b[0]["metadata"]["repo_id"], self.repo_b_id)
        self.assertEqual(second_b[0]["metadata"]["worktree_id"], self.wt_b_id)

    def test_enrich_task_dict_signature_and_reexports(self) -> None:
        sig = inspect.signature(svc_scoped._enrich_task_dict)
        self.assertEqual(
            [p.name for p in sig.parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)],
            ["settings", "task"],
        )
        self.assertEqual(sig.parameters["canon"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(sig.parameters["canon"].default)
        self.assertIs(sup_svc._enrich_task_dict, svc_scoped._enrich_task_dict)
        self.assertIs(sup_svc._canonical_internal_path, svc_scoped._canonical_internal_path)

        custom_calls: list[str] = []

        def custom_canon(raw: str) -> str:
            custom_calls.append(raw)
            return self.reg_a["path"] if raw == "alias-repo" else self.wt_a_path

        enriched = svc_scoped._enrich_task_dict(
            self.settings,
            {"id": "t-1", "repo_path": "alias-repo", "worktree_path": "alias-wt", "metadata": {}},
            path_maps=({self.reg_a["path"]: self.repo_a_id}, {self.wt_a_path: (self.repo_a_id, self.wt_a_id)}),
            canon=custom_canon,
        )
        self.assertEqual(custom_calls, ["alias-repo", "alias-wt"])
        self.assertEqual(enriched["metadata"]["repo_id"], self.repo_a_id)
        self.assertEqual(enriched["metadata"]["worktree_id"], self.wt_a_id)


if __name__ == "__main__":
    unittest.main()
