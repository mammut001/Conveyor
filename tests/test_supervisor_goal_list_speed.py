"""tests/test_supervisor_goal_list_speed.py — connection and query bounds for goal reads."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

os.environ.setdefault("CONVEYOR_AGENT_SUPERVISOR_ENABLED", "true")

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_goals as goals
from conveyor.agents.supervisor.goals import api as goals_api
from conveyor.agents.supervisor.goals import store as goals_store
from conveyor.core.config import Settings
from tests.supervisor_patch_helpers import patch_goal


def _make_settings(tmp: Path) -> Settings:
    workspace = tmp / "workspace"
    task_root = tmp / "tasks"
    mem_root = tmp / "memory"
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
        conveyor_web_token="goal-speed-test-token-0123456789-abcdef",
        chat_mode="off",
        chat_base_url=None,
        chat_api_key=None,
        chat_model=None,
        chat_tools_enabled=False,
        agent_supervisor_enabled=True,
        agent_supervisor_analyst_executor="fake",
        agent_supervisor_implementer_executor="fake",
        agent_supervisor_reviewer_executor="fake",
        agent_supervisor_max_repair_rounds=1,
        agent_supervisor_task_timeout_seconds=25,
        agent_supervisor_validation_commands=(),
    )


class GoalListSpeedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-goal-speed-")
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root)
        # Warm schema initialization so tests measure steady-state read paths.
        goals_store._connect(self.settings).close()
        ags._connect(self.settings).close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _insert_goal(self, goal_id: str, created_at: str, state: str = "running") -> None:
        conn = goals_store._connect(self.settings)
        try:
            conn.execute(
                """INSERT INTO supervisor_goals
                   (id, repo_id, worktree_id, title, outcome, max_iterations,
                    role_overrides_json, state, created_at, updated_at,
                    question, summary, stop_reason, last_next_prompt,
                    deadline_at, mode, resume_at, consecutive_failures, origin_session_id)
                   VALUES (?, 'repo-1', 'wt-1', ?, 'outcome', 6, '{}', ?, ?, ?,
                           '', '', '', '', NULL, 'outcome', NULL, 0, NULL)""",
                (goal_id, f"goal-{goal_id}", state, created_at, created_at),
            )
        finally:
            conn.close()

    def _insert_iteration(
        self,
        goal_id: str,
        n: int,
        task_id: str,
        *,
        decision: str = "continue",
        passed: int = 0,
    ) -> None:
        conn = goals_store._connect(self.settings)
        try:
            conn.execute(
                """INSERT INTO supervisor_goal_iterations
                   (goal_id, n, task_id, prompt, decision, decision_reason,
                    started_at, finished_at, task_final_state, passed, round_title)
                   VALUES (?, ?, ?, 'p', ?, 'r',
                           '2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z',
                           'completed', ?, ?)""",
                (goal_id, n, task_id, decision, passed, f"round-{n}"),
            )
        finally:
            conn.close()

    def _insert_task(self, task_id: str, state: str = "completed") -> None:
        conn = ags._connect(self.settings)
        try:
            conn.execute(
                """INSERT INTO supervisor_tasks
                   (id, goal, repo_path, state, stage, created_at, updated_at, base_sha, current_sha)
                   VALUES (?, ?, '/tmp/repo', ?, 'done',
                           '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'abc', 'abc')""",
                (task_id, f"task-{task_id}", state),
            )
            conn.commit()
        finally:
            conn.close()

    def _insert_usage(
        self,
        task_id: str,
        execution_id: str,
        inp: int,
        out: int,
        cached: int = 0,
    ) -> None:
        conn = ags._connect(self.settings)
        try:
            conn.execute(
                """INSERT INTO supervisor_executions
                   (execution_id, task_id, role, executor, model, pid, pgid,
                    status, started_at, finished_at)
                   VALUES (?, ?, 'implementer', 'pi', 'm', 1, 1,
                           'succeeded', '2026-01-01T00:00:00Z', '2026-01-01T00:00:01Z')""",
                (execution_id, task_id),
            )
            conn.execute(
                """INSERT INTO supervisor_execution_usage
                   (execution_id, task_id, role, executor, model,
                    input_tokens, output_tokens, cached_input_tokens, created_at)
                   VALUES (?, ?, 'implementer', 'pi', 'm', ?, ?, ?, '2026-01-01T00:00:01Z')""",
                (execution_id, task_id, inp, out, cached),
            )
            conn.commit()
        finally:
            conn.close()

    def _count_sqlite_connects(self, fn: Any) -> tuple[Any, int]:
        real_connect = sqlite3.connect
        count = 0

        def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            nonlocal count
            count += 1
            return real_connect(*args, **kwargs)

        with patch("sqlite3.connect", side_effect=counting_connect):
            result = fn()
        return result, count

    def test_iterations_reuses_conn_without_closing(self) -> None:
        self._insert_goal("g1", "2026-01-01T00:00:01Z")
        self._insert_iteration("g1", 1, "t1")
        expected = goals_store._iterations(self.settings, "g1")

        conn = goals_store._connect(self.settings)
        try:
            got, connects = self._count_sqlite_connects(
                lambda: goals_store._iterations(self.settings, "g1", conn=conn)
            )
            self.assertEqual(connects, 0)
            self.assertEqual(got, expected)
            # Caller's connection must remain usable.
            self.assertEqual(conn.execute("SELECT 1").fetchone()[0], 1)
        finally:
            conn.close()

    def test_goal_usage_uses_prefetched_dict_and_dedups_per_goal(self) -> None:
        iterations = [
            {"n": 1, "task_id": "t1"},
            {"n": 2, "task_id": "t1"},
            {"n": 3, "task_id": ""},
            {"n": 4, "task_id": "t2"},
        ]
        prefetched = {
            "t1": {
                "input_tokens": 100, "output_tokens": 10, "cached_input_tokens": 5,
                "runs_with_usage": 1, "runs_without_usage": 0, "runs_before_recording": 0,
            },
            "t2": {
                "input_tokens": 20, "output_tokens": 3, "cached_input_tokens": 0,
                "runs_with_usage": 1, "runs_without_usage": 1, "runs_before_recording": 0,
            },
            "other-goal-task": {
                "input_tokens": 999, "output_tokens": 999, "cached_input_tokens": 999,
                "runs_with_usage": 9, "runs_without_usage": 9, "runs_before_recording": 9,
            },
        }
        with patch.object(ags, "tasks_usage", side_effect=AssertionError("must not query")):
            total = goals_api._goal_usage(self.settings, iterations, usage_by_task=prefetched)
            empty_total = goals_api._goal_usage(self.settings, iterations, usage_by_task={})

        self.assertEqual(total, {
            "input_tokens": 120, "output_tokens": 13, "cached_input_tokens": 5,
            "runs_with_usage": 2, "runs_without_usage": 1, "runs_before_recording": 0,
        })
        self.assertEqual(empty_total, ags.empty_usage())

    def test_list_goals_uses_two_connections_one_usage_query_and_closes_before_enrich(self) -> None:
        for i in range(10):
            gid = f"g-{i:02d}"
            self._insert_goal(gid, f"2026-01-01T00:00:{i:02d}Z")
            for r in range(1, 4):
                tid = f"t-{i:02d}-{r}"
                self._insert_task(tid)
                self._insert_usage(tid, f"ex-{i:02d}-{r}", 10, 2)
                self._insert_iteration(gid, r, tid)

        real_connect = goals_api._connect
        real_iterations = goals_store._iterations
        real_tasks_usage = ags.tasks_usage
        real_enrich = goals_api._enrich_goal_dict
        opened_conns: list[sqlite3.Connection] = []
        iter_calls = 0
        usage_calls = 0

        def spy_connect(settings: Any) -> sqlite3.Connection:
            c = real_connect(settings)
            opened_conns.append(c)
            return c

        def spy_iterations(settings: Any, goal_id: str, **kwargs: Any) -> list[dict[str, Any]]:
            nonlocal iter_calls
            iter_calls += 1
            return real_iterations(settings, goal_id, **kwargs)

        def spy_tasks_usage(settings: Any, task_ids: Any) -> dict[str, dict[str, int]]:
            nonlocal usage_calls
            usage_calls += 1
            return real_tasks_usage(settings, task_ids)

        def spy_enrich(*args: Any, **kwargs: Any) -> dict[str, Any]:
            # Shared goals connection must already be closed before enriching.
            self.assertEqual(len(opened_conns), 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                opened_conns[0].execute("SELECT 1")
            return real_enrich(*args, **kwargs)

        with patch.object(goals_api, "_connect", side_effect=spy_connect), \
                patch.object(goals_store, "_iterations", side_effect=spy_iterations), \
                patch.object(ags, "tasks_usage", side_effect=spy_tasks_usage), \
                patch.object(goals_api, "_enrich_goal_dict", side_effect=spy_enrich):
            listed, sqlite_connects = self._count_sqlite_connects(
                lambda: goals.list_goals(self.settings)
            )

        self.assertEqual(len(listed), 10)
        self.assertEqual(sqlite_connects, 2)
        self.assertEqual(iter_calls, 10)
        self.assertEqual(usage_calls, 1)

    def test_list_goals_chunks_usage_queries_at_400(self) -> None:
        self._insert_goal("g-big-1", "2026-01-01T00:00:01Z")
        self._insert_goal("g-big-2", "2026-01-01T00:00:02Z")
        by_goal = {
            "g-big-1": [{"n": i + 1, "task_id": f"task-{i}"} for i in range(500)]
            + [{"n": 501, "task_id": "task-0"}, {"n": 502, "task_id": ""}],
            "g-big-2": [{"n": i + 1, "task_id": f"task-{i}"} for i in range(450, 850)],
        }
        batches: list[list[str]] = []

        def fake_tasks_usage(_settings: Any, task_ids: Any) -> dict[str, dict[str, int]]:
            batch = list(task_ids)
            batches.append(batch)
            return {tid: ags.empty_usage() for tid in batch}

        with patch_goal("_iterations", "store", new=lambda _s, gid, **_kw: by_goal[gid]), \
                patch.object(ags, "tasks_usage", side_effect=fake_tasks_usage):
            listed = goals.list_goals(self.settings)

        self.assertEqual(len(listed), 2)
        self.assertEqual([len(b) for b in batches], [400, 400, 50])
        flattened = [tid for b in batches for tid in b]
        self.assertEqual(len(flattened), 850)
        self.assertEqual(len(set(flattened)), 850)

    def test_list_goals_and_get_goal_match_old_per_goal_output(self) -> None:
        # Goal A repeats t-dup and shares t-shared with Goal B; Goal C has no rounds.
        self._insert_goal("g-a", "2026-01-01T00:00:03Z")
        self._insert_goal("g-b", "2026-01-01T00:00:02Z")
        self._insert_goal("g-c", "2026-01-01T00:00:01Z")

        self._insert_task("t-dup", state="completed")
        self._insert_task("t-shared", state="queued")
        self._insert_task("t-only-b", state="failed")
        self._insert_task("t-empty-state", state="")

        self._insert_usage("t-dup", "ex-dup-1", 100, 10, 5)
        self._insert_usage("t-shared", "ex-shared-1", 200, 20, 0)
        self._insert_usage("t-only-b", "ex-b-1", 50, 5, 10)

        self._insert_iteration("g-a", 1, "t-dup", decision="continue", passed=1)
        self._insert_iteration("g-a", 2, "t-dup", decision="continue", passed=0)
        self._insert_iteration("g-a", 3, "t-shared", decision="continue", passed=0)
        self._insert_iteration("g-a", 4, "", decision="", passed=0)
        self._insert_iteration("g-a", 5, "t-missing", decision="continue", passed=0)
        self._insert_iteration("g-a", 6, "t-empty-state", decision="continue", passed=0)

        self._insert_iteration("g-b", 1, "t-shared", decision="continue", passed=0)
        self._insert_iteration("g-b", 2, "t-only-b", decision="achieved", passed=1)

        # Reference output matching the previous per-goal / per-iteration code path.
        conn = goals_store._connect(self.settings)
        try:
            rows = conn.execute(
                "SELECT * FROM supervisor_goals ORDER BY created_at DESC, id DESC"
            ).fetchall()
        finally:
            conn.close()
        old_list: list[dict[str, Any]] = []
        for row in rows:
            raw = goals_store._goal_row_to_dict(row)
            iters = goals_store._iterations(self.settings, raw["id"])
            g = goals_api._enrich_goal_dict(raw, iters, settings=self.settings)
            tids = [str(it.get("task_id") or "") for it in iters if it.get("task_id")]
            usage_map = ags.tasks_usage(self.settings, tids)
            total = ags.empty_usage()
            for entry in usage_map.values():
                for k in total:
                    total[k] += int(entry.get(k) or 0)
            g["usage"] = total
            g["iterations_used"] = len(iters)
            old_list.append(g)

        old_raw_a = goals_store._get_goal_row(self.settings, "g-a")
        old_iters_a = goals_store._iterations(self.settings, "g-a")
        for item in old_iters_a:
            tid = item["task_id"]
            if not tid:
                item["task_state"] = ""
            else:
                task = ags.get_task(self.settings, tid)
                item["task_state"] = str(task.get("state") or "") if task else "missing"
        old_detail_a = goals_api._enrich_goal_dict(old_raw_a, old_iters_a, settings=self.settings)
        old_detail_a["usage"] = goals_api._goal_usage(self.settings, old_iters_a)
        old_detail_a["iterations"] = old_iters_a
        old_detail_a["iterations_used"] = len(old_iters_a)

        new_list = goals.list_goals(self.settings)
        self.assertEqual(new_list, old_list)

        by_id = {g["id"]: g for g in new_list}
        # t-dup counts once in g-a (100+200=300), and t-shared counts in both g-a and g-b (200+50=250).
        self.assertEqual(by_id["g-a"]["usage"], {
            "input_tokens": 300, "output_tokens": 30, "cached_input_tokens": 5,
            "runs_with_usage": 2, "runs_without_usage": 0, "runs_before_recording": 0,
        })
        self.assertEqual(by_id["g-b"]["usage"], {
            "input_tokens": 250, "output_tokens": 25, "cached_input_tokens": 10,
            "runs_with_usage": 2, "runs_without_usage": 0, "runs_before_recording": 0,
        })
        self.assertEqual(by_id["g-c"]["usage"], ags.empty_usage())

        new_detail_a = goals.get_goal(self.settings, "g-a")
        self.assertEqual(new_detail_a, old_detail_a)
        self.assertEqual(
            [it["task_state"] for it in new_detail_a["iterations"]],
            ["completed", "completed", "queued", "", "missing", ""],
        )

    def test_get_goal_reads_task_states_in_one_connection(self) -> None:
        self._insert_goal("g-detail", "2026-01-01T00:00:01Z")
        for i in range(10):
            tid = f"td-{i}"
            self._insert_task(tid, state="completed" if i % 2 == 0 else "running")
            self._insert_iteration("g-detail", i + 1, tid)
        self._insert_iteration("g-detail", 11, "")
        self._insert_iteration("g-detail", 12, "td-missing")

        with patch.object(ags, "get_task", side_effect=AssertionError("must use task_states")):
            detail, connects = self._count_sqlite_connects(
                lambda: goals.get_goal(self.settings, "g-detail")
            )

        # _get_goal_row + _iterations + task_states + tasks_usage
        self.assertEqual(connects, 4)
        self.assertEqual(detail["iterations"][10]["task_state"], "")
        self.assertEqual(detail["iterations"][11]["task_state"], "missing")
        self.assertEqual(detail["iterations"][0]["task_state"], "completed")
        self.assertEqual(detail["iterations"][1]["task_state"], "running")

    def test_task_states_chunks_and_skips_empty_input(self) -> None:
        empty, connects = self._count_sqlite_connects(lambda: ags.task_states(self.settings, []))
        self.assertEqual(empty, {})
        self.assertEqual(connects, 0)

        conn = ags._connect(self.settings)
        try:
            conn.executemany(
                """INSERT INTO supervisor_tasks
                   (id, goal, repo_path, state, stage, created_at, updated_at, base_sha, current_sha)
                   VALUES (?, 'g', '/tmp/repo', ?, 'done',
                           '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 'abc', 'abc')""",
                [(f"bulk-{i}", "completed" if i % 2 == 0 else "queued") for i in range(850)],
            )
            conn.commit()
        finally:
            conn.close()

        ids = [f"bulk-{i}" for i in range(850)] + ["bulk-0", "", "absent-id"]
        real_connect_ro = ags._connect_ro
        param_counts: list[int] = []

        class _SpyConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, params: Any = ()) -> Any:
                param_counts.append(len(params))
                return self._inner.execute(sql, params)

            def close(self) -> None:
                self._inner.close()

        def spy_connect_ro(settings: Any) -> Any:
            return _SpyConn(real_connect_ro(settings))

        with patch("conveyor.agents.supervisor.runtime.tasks._connect_ro", side_effect=spy_connect_ro):
            got, bulk_connects = self._count_sqlite_connects(
                lambda: ags.task_states(self.settings, ids)
            )

        self.assertEqual(bulk_connects, 1)
        self.assertEqual(param_counts, [400, 400, 51])
        self.assertEqual(len(got), 850)
        self.assertEqual(got["bulk-0"], "completed")
        self.assertEqual(got["bulk-1"], "queued")
        self.assertNotIn("absent-id", got)
        self.assertNotIn("", got)

        tuple_got = ags.task_states(self.settings, ("bulk-0", "bulk-1"))
        set_got = ags.task_states(self.settings, {"bulk-0", "bulk-1"})
        self.assertEqual(tuple_got, {"bulk-0": "completed", "bulk-1": "queued"})
        self.assertEqual(set_got, {"bulk-0": "completed", "bulk-1": "queued"})


if __name__ == "__main__":
    unittest.main()
