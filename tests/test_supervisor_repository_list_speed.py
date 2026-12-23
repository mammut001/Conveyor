from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc
from conveyor.agents.supervisor.runtime.models import SupervisorStateError
from conveyor.agents.supervisor.runtime.worktree import _has_live_gitdir
from conveyor.agents.supervisor.service import worktrees as worktrees_svc
from conveyor.core.config import Settings
from conveyor.core.transcript_store import TranscriptStore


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
        conveyor_web_token="tok-speed-test-0123456789abcdef",
        chat_mode="off",
        agent_supervisor_enabled=True,
    )


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    (repo_dir / "README.md").write_text("# Test repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


def _insert_task_with_state(settings: Settings, task_id: str, repo_path: str, wt_path: str, state: str) -> None:
    now = ags._utc_now()
    conn = ags._connect(settings)
    try:
        with conn:
            conn.execute(
                """INSERT INTO supervisor_tasks
                   (id, goal, repo_path, worktree_path, branch, base_sha, current_sha,
                    state, stage, coordinator_model, analyst_model, implementer_executor,
                    reviewer_model, repair_round, max_repair_rounds, created_at, updated_at, metadata_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    "goal",
                    repo_path,
                    wt_path,
                    "",
                    "",
                    "",
                    state,
                    state,
                    "",
                    "",
                    "",
                    "",
                    0,
                    1,
                    now,
                    now,
                    "{}",
                ),
            )
    finally:
        conn.close()


class _RecordingConnection:
    """Thin proxy around sqlite3.Connection that records executed SQL strings."""

    def __init__(self, inner: sqlite3.Connection, log: list[str]) -> None:
        self._inner = inner
        self._log = log

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        self._log.append(sql)
        return self._inner.execute(sql, *args, **kwargs)

    def __enter__(self) -> _RecordingConnection:
        self._log.append("BEGIN")
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        return self._inner.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class RepositoryListSpeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="conv-repo-speed-"))
        self.settings = _make_settings(self.tmp)
        self.repo_dir = self.tmp / "workspace" / "repo"
        _init_git_repo(self.repo_dir)
        self.repo, _ = svc.register_repository(self.settings, path=str(self.repo_dir), name="demo")
        self.repo_id = self.repo["id"]

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_validate_worktree_registered_paths_option(self) -> None:
        created = svc.create_managed_worktree(self.settings, self.repo_id, branch="feat-opt")
        wt_path = created["path"]
        canon_repo = self.repo["path"]
        canon_wt = ags._canonical_path(wt_path)

        # With registered_paths given: skips repo_is_git_dir, registered_worktree_of
        # and is_git_worktree (git already listed the path; a file check is used instead).
        with (
            patch("conveyor.agents.supervisor.runtime.worktree.repo_is_git_dir") as m_repo,
            patch("conveyor.agents.supervisor.runtime.worktree.registered_worktree_of") as m_reg,
            patch(
                "conveyor.agents.supervisor.runtime.worktree.is_git_worktree",
                wraps=ags.is_git_worktree,
            ) as m_wt,
        ):
            ok, reason = ags.validate_worktree(
                self.settings,
                canon_repo,
                wt_path,
                registered_paths=frozenset({canon_wt}),
            )
            self.assertEqual((ok, reason), (True, "ok"))
            self.assertEqual(m_repo.call_count, 0)
            self.assertEqual(m_reg.call_count, 0)
            self.assertEqual(m_wt.call_count, 0)

        # Not in registered_paths (including empty frozenset) is rejected.
        ok, reason = ags.validate_worktree(
            self.settings,
            canon_repo,
            wt_path,
            registered_paths=frozenset(),
        )
        self.assertEqual((ok, reason), (False, "这个工作目录不属于所选仓库，换一个再试"))

        # External path outside managed roots is still rejected even if in registered_paths.
        ext_wt = self.tmp / "external-wt"
        subprocess.run(
            ["git", "-C", canon_repo, "worktree", "add", "-b", "ext-opt", str(ext_wt)],
            check=True,
            capture_output=True,
        )
        canon_ext = ags._canonical_path(str(ext_wt))
        ok, reason = ags.validate_worktree(
            self.settings,
            canon_repo,
            str(ext_wt),
            registered_paths=frozenset({canon_ext}),
        )
        self.assertEqual(
            (ok, reason),
            (False, "这个工作目录不在 Conveyor 管理的位置里，请用在项目页新建的工作目录"),
        )

        # Broken .git file is still rejected even if in registered_paths.
        (Path(wt_path) / ".git").write_text("gitdir: /nonexistent/broken\n", encoding="utf-8")
        ok, reason = ags.validate_worktree(
            self.settings,
            canon_repo,
            wt_path,
            registered_paths=frozenset({canon_wt}),
        )
        self.assertEqual((ok, reason), (False, "这个路径不是 Git 的工作目录"))

        # Default registered_paths=None keeps calling repo_is_git_dir and registered_worktree_of.
        with (
            patch(
                "conveyor.agents.supervisor.runtime.worktree.repo_is_git_dir",
                wraps=ags.repo_is_git_dir,
            ) as m_repo,
            patch(
                "conveyor.agents.supervisor.runtime.worktree.registered_worktree_of",
                wraps=ags.registered_worktree_of,
            ) as m_reg,
        ):
            ok, _ = ags.validate_worktree(self.settings, canon_repo, str(ext_wt))
            self.assertFalse(ok)
            self.assertEqual(m_repo.call_count, 1)
            # External path fails managed-root check before registered_worktree_of.
            self.assertEqual(m_reg.call_count, 0)

        # Restore .git isn't needed for a fresh managed wt check with default None.
        created2 = svc.create_managed_worktree(self.settings, self.repo_id, branch="feat-default")
        with (
            patch(
                "conveyor.agents.supervisor.runtime.worktree.repo_is_git_dir",
                wraps=ags.repo_is_git_dir,
            ) as m_repo,
            patch(
                "conveyor.agents.supervisor.runtime.worktree.registered_worktree_of",
                wraps=ags.registered_worktree_of,
            ) as m_reg,
        ):
            ok, reason = ags.validate_worktree(self.settings, canon_repo, created2["path"])
            self.assertEqual((ok, reason), (True, "ok"))
            self.assertEqual(m_repo.call_count, 1)
            self.assertEqual(m_reg.call_count, 1)

    def test_list_repositories_subprocess_and_query_counts(self) -> None:
        # 1 main + 6 managed worktrees = 7 total.
        for i in range(6):
            svc.create_managed_worktree(self.settings, self.repo_id, branch=f"wt-{i}")

        # Warm DB schema and transcript sessions to measure steady-state polling.
        warm = svc.list_repositories(self.settings)
        self.assertEqual(len(warm[0]["worktrees"]), 7)

        real_run = subprocess.run
        recorded_cmds: list[list[str]] = []

        def _counting_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            recorded_cmds.append(list(cmd) if isinstance(cmd, (list, tuple)) else [str(cmd)])
            return real_run(cmd, *args, **kwargs)

        validate_kwargs: list[dict[str, Any]] = []
        real_validate = ags.validate_worktree

        def _spy_validate(*args: Any, **kwargs: Any) -> tuple[bool, str]:
            validate_kwargs.append(dict(kwargs))
            return real_validate(*args, **kwargs)

        with (
            patch("subprocess.run", side_effect=_counting_run),
            patch.object(ags, "validate_worktree", side_effect=_spy_validate),
            patch.object(
                ags,
                "has_active_task_for_worktree",
                wraps=ags.has_active_task_for_worktree,
            ) as m_has_active,
            patch.object(
                ags,
                "active_worktree_paths",
                wraps=ags.active_worktree_paths,
            ) as m_active_paths,
        ):
            repos = svc.list_repositories(self.settings)

        self.assertEqual(len(repos), 1)
        self.assertEqual(len(repos[0]["worktrees"]), 7)
        # 1 (git worktree list) + 2 (_detect_default_branch); worktrees need no git call.
        self.assertEqual(
            len(recorded_cmds),
            3,
            f"expected 10 subprocesses, got {len(recorded_cmds)}: {recorded_cmds}",
        )
        self.assertEqual(m_has_active.call_count, 0)
        self.assertEqual(m_active_paths.call_count, 1)
        self.assertEqual(len(validate_kwargs), 6)
        for kw in validate_kwargs:
            self.assertIsInstance(kw.get("registered_paths"), frozenset)
            self.assertEqual(len(kw["registered_paths"]), 7)

    def test_first_registration_passes_registered_paths(self) -> None:
        wt_dir = Path(ags._managed_worktree_root(self.settings)) / "manual-managed"
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", self.repo["path"], "worktree", "add", "-b", "manual-b", str(wt_dir)],
            check=True,
            capture_output=True,
        )

        seen_kwargs: list[dict[str, Any]] = []
        real_validate = ags.validate_worktree

        def _spy_validate(*args: Any, **kwargs: Any) -> tuple[bool, str]:
            seen_kwargs.append(dict(kwargs))
            return real_validate(*args, **kwargs)

        with patch.object(ags, "validate_worktree", side_effect=_spy_validate):
            repos = svc.list_repositories(self.settings)

        wt_by_branch = {w["branch"]: w for w in repos[0]["worktrees"]}
        self.assertTrue(wt_by_branch["manual-b"]["managed"])
        # Called twice for the newly registered managed worktree: insert branch + results loop.
        self.assertEqual(len(seen_kwargs), 2)
        for kw in seen_kwargs:
            self.assertIsInstance(kw.get("registered_paths"), frozenset)
            self.assertIn(ags._canonical_path(str(wt_dir)), kw["registered_paths"])

    def test_list_repositories_equality_across_worktree_kinds(self) -> None:
        wt_ok = svc.create_managed_worktree(self.settings, self.repo_id, branch="wt-ok")
        wt_git_locked = svc.create_managed_worktree(self.settings, self.repo_id, branch="wt-git-locked")
        wt_missing = svc.create_managed_worktree(self.settings, self.repo_id, branch="wt-missing")
        wt_broken = svc.create_managed_worktree(self.settings, self.repo_id, branch="wt-broken")
        wt_active = svc.create_managed_worktree(self.settings, self.repo_id, branch="wt-active")
        wt_waiting = svc.create_managed_worktree(self.settings, self.repo_id, branch="wt-waiting")

        ext_wt = self.tmp / "external-wt"
        subprocess.run(
            ["git", "-C", self.repo["path"], "worktree", "add", "-b", "wt-external", str(ext_wt)],
            check=True,
            capture_output=True,
        )

        # git-lock one worktree
        subprocess.run(
            ["git", "-C", self.repo["path"], "worktree", "lock", wt_git_locked["path"]],
            check=True,
            capture_output=True,
        )
        # remove folder for missing worktree (branch remains)
        shutil.rmtree(wt_missing["path"])
        # corrupt .git file for broken worktree (folder still exists and git still lists it)
        (Path(wt_broken["path"]) / ".git").write_text("gitdir: /does/not/exist\n", encoding="utf-8")
        # active task states
        _insert_task_with_state(self.settings, "t-impl", self.repo["path"], wt_active["path"], "implementing")
        _insert_task_with_state(self.settings, "t-wait", self.repo["path"], wt_waiting["path"], "waiting_user")

        repos = svc.list_repositories(self.settings)
        by_branch = {w["branch"]: w for w in repos[0]["worktrees"]}

        expected = {
            "main": (True, False, False, False, "ready"),
            "wt-ok": (False, True, False, False, "ready"),
            "wt-git-locked": (False, True, True, False, "ready"),
            "wt-missing": (False, True, False, True, "missing"),
            "wt-broken": (False, False, False, False, "ready"),
            "wt-external": (False, False, False, False, "ready"),
            "wt-active": (False, True, True, False, "ready"),
            "wt-waiting": (False, True, False, False, "ready"),
        }
        self.assertEqual(set(by_branch.keys()), set(expected.keys()))
        for branch, exp_tuple in expected.items():
            w = by_branch[branch]
            actual = (w["is_main"], w["managed"], w["locked"], w["missing"], w["state"])
            self.assertEqual(actual, exp_tuple, f"mismatch for branch {branch}")

        # External git change shows up on the very next poll (no cross-request caching).
        subprocess.run(
            ["git", "-C", self.repo["path"], "worktree", "unlock", wt_git_locked["path"]],
            check=True,
            capture_output=True,
        )
        repos_after = svc.list_repositories(self.settings)
        by_branch_after = {w["branch"]: w for w in repos_after[0]["worktrees"]}
        self.assertFalse(by_branch_after["wt-git-locked"]["locked"])

        # Sanity: active_worktree_paths locks wt-active even when active_by_wt is empty.
        conn = worktrees_svc._connect(self.settings)
        try:
            repo_row = dict(
                conn.execute(
                    "SELECT * FROM supervisor_repositories WHERE id = ?",
                    (self.repo_id,),
                ).fetchone()
            )
        finally:
            conn.close()
        synced = worktrees_svc._sync_repo_worktrees(self.settings, repo_row, active_by_wt={})
        synced_by_branch = {w["branch"]: w for w in synced}
        self.assertTrue(synced_by_branch["wt-active"]["locked"])
        self.assertFalse(synced_by_branch["wt-ok"]["locked"])

    def test_active_worktree_paths_matches_has_active_task_for_worktree(self) -> None:
        all_states = (
            "pending_dispatch",
            "queued",
            "dispatching",
            "analyzing",
            "implementing",
            "reviewing",
            "repair_pending",
            "waiting_user",
            "done",
            "failed",
            "cancelled",
        )
        paths_by_state: dict[str, str] = {}
        for idx, state in enumerate(all_states):
            raw_path = str(self.tmp / f"wt-state-{idx}") + "/"
            paths_by_state[state] = raw_path
            _insert_task_with_state(self.settings, f"task-{state}", self.repo["path"], raw_path, state)
        # Empty path should never appear in active_worktree_paths.
        _insert_task_with_state(self.settings, "task-empty", self.repo["path"], "", "queued")

        active_set = ags.active_worktree_paths(self.settings)
        expected_active = {
            ags._canonical_path(p)
            for p in paths_by_state.values()
            if ags.has_active_task_for_worktree(self.settings, p)
        }
        self.assertEqual(active_set, expected_active)
        self.assertEqual(len(active_set), 7)

    def test_ensure_session_touch_false_skips_write_transaction(self) -> None:
        db_path = self.tmp / "transcripts.sqlite3"
        store = TranscriptStore(db_path)

        created = store.insert_session_if_absent("s-ro", title="Keep Title")
        self.assertTrue(store.archive_session("s-ro"))
        archived = store.get_session("s-ro")
        assert archived is not None

        sql_log: list[str] = []
        real_connect = store._connect

        def _wrapped_connect() -> _RecordingConnection:
            return _RecordingConnection(real_connect(), sql_log)

        with patch.object(store, "_connect", side_effect=_wrapped_connect):
            res1 = store.insert_session_if_absent("s-ro", title="New Title")
            res2 = store.ensure_session("s-ro", title="Other Title", touch=False)

        for res in (res1, res2):
            self.assertEqual(res["archived"], 1)
            self.assertEqual(res["title"], "Keep Title")
            self.assertEqual(res["updated_at"], created["updated_at"])

        upper_sql = [s.strip().upper() for s in sql_log]
        self.assertTrue(any(s.startswith("SELECT ") for s in upper_sql))
        for stmt in upper_sql:
            self.assertFalse(stmt.startswith("BEGIN"), f"unexpected write tx: {sql_log}")
            self.assertFalse(stmt.startswith("INSERT"), f"unexpected insert: {sql_log}")
            self.assertFalse(stmt.startswith("UPDATE"), f"unexpected update: {sql_log}")

        # Missing row still falls through to INSERT and returns the created row.
        sql_log.clear()
        with patch.object(store, "_connect", side_effect=_wrapped_connect):
            inserted = store.ensure_session("s-new", title="Created Title", touch=False)
        self.assertEqual(inserted["id"], "s-new")
        self.assertEqual(inserted["title"], "Created Title")
        self.assertEqual(inserted["archived"], 0)
        self.assertTrue(any(s.strip().upper().startswith("INSERT") for s in sql_log))


class TargetIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="conv-target-id-"))
        self.repo_dir = self.tmp / "repo"
        _init_git_repo(self.repo_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_uses_one_rev_parse_and_reports_head(self) -> None:
        real_run = subprocess.run
        cmds: list[list[str]] = []

        def _counting_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, (list, tuple)):
                cmds.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with patch("subprocess.run", side_effect=_counting_run):
            ident = ags.target_identity(str(self.repo_dir))

        rev_parse = [c for c in cmds if "rev-parse" in c]
        self.assertEqual(len(rev_parse), 1, f"expected one rev-parse, got {rev_parse}")
        head = real_run(
            ["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(ident["sha"], head)
        self.assertEqual(len(ident["fingerprint"]), 64)
        self.assertEqual(ags.target_identity(str(self.repo_dir)), ident)

    def test_accepts_newline_in_worktree_path(self) -> None:
        odd = self.tmp / "odd\nname"
        _init_git_repo(odd)
        ident = ags.target_identity(str(odd))
        head = subprocess.run(
            ["git", "-C", str(odd), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(ident["sha"], head)

    def test_rejects_unborn_head(self) -> None:
        empty = self.tmp / "empty"
        subprocess.run(["git", "init", "-b", "main", str(empty)], check=True, capture_output=True)
        with self.assertRaises(SupervisorStateError):
            ags.target_identity(str(empty))

    def test_rejects_subdirectory_of_repository(self) -> None:
        sub = self.repo_dir / "sub"
        sub.mkdir()
        with self.assertRaises(SupervisorStateError):
            ags.target_identity(str(sub))


class LiveGitdirTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="conv-live-gitdir-"))
        self.wt = self.tmp / "wt"
        self.wt.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_relative_gitdir_is_live_until_admin_dir_is_deleted(self) -> None:
        admin = self.tmp / "admin"
        admin.mkdir()
        (admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (self.wt / ".git").write_text("gitdir: ../admin\n", encoding="utf-8")
        self.assertTrue(_has_live_gitdir(str(self.wt)))
        shutil.rmtree(admin)
        self.assertFalse(_has_live_gitdir(str(self.wt)))

    def test_missing_dot_git_is_not_live(self) -> None:
        self.assertFalse(_has_live_gitdir(str(self.wt)))

    def test_garbage_dot_git_is_not_live(self) -> None:
        (self.wt / ".git").write_bytes(b"\xff\xfe not a gitdir file")
        self.assertFalse(_has_live_gitdir(str(self.wt)))
        (self.wt / ".git").write_text("hello world\n", encoding="utf-8")
        self.assertFalse(_has_live_gitdir(str(self.wt)))

    def test_dot_git_directory_needs_head(self) -> None:
        (self.wt / ".git").mkdir()
        self.assertFalse(_has_live_gitdir(str(self.wt)))
        (self.wt / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        self.assertTrue(_has_live_gitdir(str(self.wt)))


class EnumerateGitWorktreesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="conv-enum-wt-"))
        self.settings = _make_settings(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_plain_directory_has_no_worktrees(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(worktrees_svc._enumerate_git_worktrees(self.settings, str(plain)), [])

    def test_bare_repository_has_no_worktrees(self) -> None:
        bare = self.tmp / "bare.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        canon = ags._canonical_path(str(bare))
        self.assertEqual(worktrees_svc._enumerate_git_worktrees(self.settings, canon), [])


if __name__ == "__main__":
    unittest.main()
