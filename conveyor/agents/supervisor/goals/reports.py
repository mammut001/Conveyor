from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc
from conveyor.agents.goal_notify import goal_status_label, notify_goal_digest
from conveyor.core.redaction import redact_text, truncate

from .api import (
    _goal_usage,
)
from .constants import (
    DECISION_ACHIEVED,
    DIGEST_EVERY_ROUNDS,
    DIGEST_INTERVAL_SECONDS,
    DIGEST_RECENT_TITLES,
    GOAL_ACHIEVED,
    GOAL_FAILED,
    GOAL_RUNNING,
    GOAL_STOPPED,
    GOAL_TERMINAL_STATES,
    GOAL_WAITING_USER,
    LATE_ROUND_MARKER,
    MAX_FINISH_REPORT_BULLETS,
    STOP_REASON_DEADLINE,
)
from .store import (
    _connect,
    _format_utc,
    _iteration_completed,
    _iteration_ran,
    _parse_utc,
    _utc_now,
    digests_enabled,
)
from . import api
from . import store

log = logging.getLogger("conveyor.supervisor_goals")

_GOAL_REPORTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS supervisor_goal_reports (
    goal_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    card_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
)
"""


def _positive_int(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit() and int(raw.strip()) > 0:
        return int(raw.strip())
    return 0


def _clip_report_detail(text: Any, limit: int = 200) -> str:
    collapsed = " ".join(redact_text(str(text or "")).split())
    if len(collapsed) > limit:
        return collapsed[:limit] + "…"
    return collapsed


def _format_zh_hm(elapsed_seconds: int) -> str:
    total_mins = max(0, int(elapsed_seconds)) // 60
    if total_mins <= 0:
        return "不到 1 分钟"
    hours, mins = divmod(total_mins, 60)
    if hours == 0:
        return f"{mins} 分"
    if mins == 0:
        return f"{hours} 小时"
    return f"{hours} 小时 {mins} 分"


def _format_elapsed_zh(created_at: Any, updated_at: Any) -> str:
    start_dt = _parse_utc(created_at)
    if start_dt is None:
        return "用时不到 1 分钟"
    end_dt = _parse_utc(updated_at) or store._now()
    elapsed_seconds = max(0, int((end_dt - start_dt).total_seconds()))
    hm = _format_zh_hm(elapsed_seconds)
    if hm == "不到 1 分钟":
        return "用时不到 1 分钟"
    return f"用时 {hm}"


def _resolve_report_iterations(settings: Any, goal: dict[str, Any]) -> list[dict[str, Any]]:
    goal_id = str(goal.get("id") or "").strip()
    if goal_id and settings is not None and getattr(settings, "codex_memory_root", ""):
        try:
            db_iters = store._iterations(settings, goal_id)
            if db_iters:
                return db_iters
        except Exception:
            pass
    raw = goal.get("iterations")
    if isinstance(raw, list):
        return [it for it in raw if isinstance(it, dict)]
    return []


# ---------------------------------------------------------------------------
# integrity warnings: the agent may have edited the checks that judged it
# ---------------------------------------------------------------------------

INTEGRITY_STATES = (GOAL_ACHIEVED, GOAL_WAITING_USER, "exhausted", GOAL_STOPPED, GOAL_FAILED)
MAX_INTEGRITY_LINES = 8
_INTEGRITY_LINE_CHARS = 200
_INTEGRITY_CACHE_MAX = 512
_INTEGRITY_CACHE: dict[tuple[str, str], list[str]] = {}
_INTEGRITY_TEST_SUFFIXES = (
    ".test.ts", ".test.tsx", ".test.js", ".test.jsx",
    ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx",
)
_INTEGRITY_CONFIG_NAMES = ("conftest.py", "pytest.ini", "tox.ini", "makefile")
_INTEGRITY_CATEGORY_NAMES = {
    "test": ("已有测试", {"M": "被修改", "D": "被删除", "R": "被重命名"}),
    "check": ("检查脚本", {"M": "被改动", "D": "被删除", "R": "被重命名"}),
    "config": ("验证配置", {"M": "被改动", "D": "被删除", "R": "被重命名"}),
}


def _integrity_category(path: str) -> str:
    """Return 'test' / 'check' / 'config' for a verification-related path, '' otherwise."""
    lowered = path.replace("\\", "/").strip().lower()
    if not lowered:
        return ""
    name = lowered.rsplit("/", 1)[-1]
    if lowered.startswith("tests/") or lowered.startswith("test/"):
        return "test"
    if lowered.startswith(".github/workflows/"):
        return "config"
    if lowered.startswith("scripts/") and (name.startswith("check") or name.startswith("verify")):
        return "check"
    if (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py"):
        return "test"
    if name.endswith(_INTEGRITY_TEST_SUFFIXES):
        return "test"
    if name in _INTEGRITY_CONFIG_NAMES:
        return "config"
    return ""


def integrity_warnings(files: Any) -> list[str]:
    """Warn about changed verification files (tests, check script, test/CI config).

    `files` is the `files` list of a worktree diff payload: dicts with `path` and a
    `status` letter (A/M/D/R/?). Only modified, deleted or renamed entries warn: a
    newly added test file is normal. Pure and deterministic; never raises.
    """
    if not isinstance(files, (list, tuple)):
        return []
    lines: list[str] = []
    for entry in files:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip().upper()[:1]
        if status not in ("M", "D", "R"):
            continue
        raw_path = str(entry.get("path") or "").replace("\\", "/").strip()
        category = _integrity_category(raw_path)
        if not category:
            continue
        noun, verbs = _INTEGRITY_CATEGORY_NAMES[category]
        lines.append(f"{noun}{verbs[status]}：{raw_path}")
        if len(lines) >= MAX_INTEGRITY_LINES:
            break
    return lines


def _goal_integrity_warnings(
    settings: Any,
    goal: dict[str, Any],
    *,
    state: str | None = None,
    cached: bool = True,
) -> list[str]:
    """Best-effort integrity warnings for a goal's whole-goal diff. Never raises.

    Returns [] when the goal has no id, its worktree is unmanaged or missing, or
    anything fails. Results are cached by (goal id, updated_at) when `cached`.
    """
    try:
        if settings is None:
            return []
        goal_id = str(goal.get("id") or "").strip()
        if not goal_id:
            return []
        key = (goal_id, str(goal.get("updated_at") or ""))
        if cached and key in _INTEGRITY_CACHE:
            return list(_INTEGRITY_CACHE[key])
        _repo_path, worktree_path, managed = api._scope_paths(settings, goal)
        if not managed or not Path(worktree_path).is_dir():
            lines: list[str] = []
        else:
            payload = api.get_goal_diff(settings, goal_id)
            lines = integrity_warnings(payload.get("files") or [])
        if cached:
            if len(_INTEGRITY_CACHE) >= _INTEGRITY_CACHE_MAX:
                _INTEGRITY_CACHE.clear()
            _INTEGRITY_CACHE[key] = list(lines)
        return list(lines)
    except Exception:
        log.debug("integrity warnings skipped for goal", exc_info=True)
        return []


def _integrity_report_lines(settings: Any, goal: dict[str, Any], state: str) -> list[str]:
    if state not in INTEGRITY_STATES:
        return []
    warnings = _goal_integrity_warnings(settings, goal, state=state)
    if not warnings:
        return []
    return [
        "⚠ 请复核：这个目标改动了验证相关文件，已达成的结论可能不可靠。",
        *(f"- {line}" for line in warnings),
    ]


def _integrity_prompt_lines(settings: Any, goal: dict[str, Any]) -> list[str]:
    warnings = _goal_integrity_warnings(settings, goal, cached=False)
    if not warnings:
        return []
    return [
        "",
        "--- 验证相关文件改动（由执行方在本目标中改动，请复核）---",
        *(line[:_INTEGRITY_LINE_CHARS] for line in warnings),
        "注意：如果检查脚本或已有测试被削弱（放宽断言、删除用例、跳过检查、改动检查脚本），"
        "即使 owner 的检查全部通过，也不要直接判为 achieved，应在 reason 里说明。",
        "-------------------------",
    ]


def _is_check_script_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("name") == "check-script":
        return True
    argv = entry.get("argv")
    if isinstance(argv, (list, tuple)) and tuple(argv) == ("sh", "scripts/check.sh"):
        return True
    return "scripts/check.sh" in str(entry.get("command") or "")


_CHECK_SCRIPT_STATUS_LINES = {
    "passed": "自动检查：scripts/check.sh（最后一轮 通过）",
    "failed": "自动检查：scripts/check.sh（最后一轮 没通过）",
    "not_run": "自动检查：scripts/check.sh（最后一轮没有跑到检查就停了）",
    "never_ran": "自动检查：scripts/check.sh（还没有跑过检查）",
}


def _task_check_script_passed(settings: Any, task_id: str) -> bool | None:
    """Return the stored `check-script` outcome for `task_id`, or None if validation did not run."""
    tid = str(task_id or "").strip()
    if not tid or settings is None or not getattr(settings, "codex_memory_root", ""):
        return None
    try:
        acc = ags.latest_acceptance(settings, tid)
    except Exception:
        return None
    if not isinstance(acc, dict):
        return None
    checks = acc.get("executed_checks") or []
    if not isinstance(checks, list):
        return None
    for chk in checks:
        if _is_check_script_entry(chk):
            return bool(chk.get("passed"))
    return None


def _last_round_check_script_status(settings: Any, iterations: list[dict[str, Any]]) -> str:
    """Classify `scripts/check.sh` outcome using stored validation results only."""
    ran = [it for it in iterations if _iteration_ran(it)]
    if not ran:
        return "never_ran"
    last_result = _task_check_script_passed(settings, str(ran[-1].get("task_id") or ""))
    if last_result is True:
        return "passed"
    if last_result is False:
        return "failed"
    return "not_run"


def _last_round_check_script_passed(settings: Any, iterations: list[dict[str, Any]]) -> bool | None:
    status = _last_round_check_script_status(settings, iterations)
    if status == "passed":
        return True
    if status == "failed":
        return False
    return None


def _resolve_report_scope(
    settings: Any,
    goal: dict[str, Any],
    iterations: list[dict[str, Any]],
) -> dict[str, Any]:
    repo_id = str(goal.get("repo_id") or "").strip()
    worktree_id = str(goal.get("worktree_id") or "").strip()
    repo_name = str(goal.get("repo_name") or "").strip()
    repo_path = ""
    worktree_path = ""
    branch = ""
    target_branch = ""
    commits_ahead = 0

    if settings is not None and getattr(settings, "codex_memory_root", "") and repo_id and worktree_id:
        try:
            conn = svc._connect(settings)
            try:
                repo_row = conn.execute(
                    "SELECT name, canonical_path FROM supervisor_repositories WHERE id = ?",
                    (repo_id,),
                ).fetchone()
                wt_row = conn.execute(
                    "SELECT canonical_path, branch FROM supervisor_worktrees WHERE id = ?",
                    (worktree_id,),
                ).fetchone()
            finally:
                conn.close()
            if repo_row is not None:
                repo_name = repo_name or str(repo_row["name"] or "").strip()
                repo_path = str(repo_row["canonical_path"] or "")
            if wt_row is not None:
                worktree_path = str(wt_row["canonical_path"] or "")
                branch = str(wt_row["branch"] or "").strip()
        except Exception:
            pass

    folder_present = bool(worktree_path) and Path(worktree_path).is_dir()
    if worktree_path and repo_path and Path(repo_path).is_dir() and (folder_present or branch):
        try:
            from conveyor.agents.supervisor.merge import git as merge_git
            from conveyor.agents.supervisor.merge import scope as merge_scope

            if not branch:
                branch = merge_git._current_branch(settings, worktree_path)
            target_branch = merge_scope._target_branch(
                settings,
                {"main_path": repo_path, "worktree_path": worktree_path},
            )
            if folder_present:
                if target_branch and merge_git._branch_exists(settings, worktree_path, target_branch):
                    commits_ahead = merge_scope._commits_ahead(
                        settings,
                        {"worktree_path": worktree_path},
                        target_branch,
                    )
                else:
                    first_task_id = next(
                        (str(it.get("task_id") or "") for it in iterations if it.get("task_id")),
                        "",
                    )
                    first_task = ags.get_task(settings, first_task_id) if first_task_id else None
                    base_sha = str((first_task or {}).get("base_sha") or "").strip()
                    if base_sha:
                        rc, out, _ = merge_git._git(
                            settings,
                            worktree_path,
                            ["rev-list", "--count", f"{base_sha}..HEAD"],
                        )
                        if rc == 0:
                            commits_ahead = int(out.strip() or "0")
            elif branch and target_branch and merge_git._branch_exists(settings, repo_path, branch):
                # 文件夹丢了（例如整个 worktrees/supervisor 被删）：分支还在，
                # 提交数从主工作目录那边数，报告照样说清楚改动在哪。
                rc, out, _ = merge_git._git(
                    settings,
                    repo_path,
                    ["rev-list", "--count", f"refs/heads/{target_branch}..refs/heads/{branch}"],
                )
                if rc == 0:
                    commits_ahead = int(out.strip() or "0")
        except Exception:
            pass

    if not repo_name:
        repo_name = str(goal.get("title") or "").strip() or "当前项目"
    if not target_branch:
        target_branch = "main"

    return {
        "repo_id": repo_id,
        "worktree_id": worktree_id,
        "repo_name": repo_name,
        "branch": branch,
        "target_branch": target_branch,
        "commits_ahead": max(0, int(commits_ahead)),
    }


def _build_finish_report_bundle(
    settings: Any,
    goal: dict[str, Any],
    *,
    state: str | None = None,
) -> tuple[str, dict[str, Any]]:
    from .prompts import _repo_uses_check_script
    eff_state = str(state if state is not None else goal.get("state") or "").strip()
    stop_reason = str(goal.get("stop_reason") or "").strip()
    label = goal_status_label(eff_state, stop_reason)
    if stop_reason == STOP_REASON_DEADLINE and LATE_ROUND_MARKER in str(goal.get("summary") or ""):
        label = "时间快到了，剩下的时间不够再跑一轮"

    iterations = _resolve_report_iterations(settings, goal)
    if iterations:
        enriched = api._enrich_goal_dict(goal, iterations)
        rounds_total = int(enriched["rounds_total"])
        rounds_passed = int(enriched["rounds_passed"])
    else:
        rounds_total = _positive_int(goal.get("rounds_total")) or _positive_int(goal.get("iterations_used"))
        rounds_passed = _positive_int(goal.get("rounds_passed"))

    scope = _resolve_report_scope(settings, goal, iterations)
    elapsed_zh = _format_elapsed_zh(goal.get("created_at"), goal.get("updated_at"))

    usage = goal.get("usage")
    if not isinstance(usage, dict):
        # Older callers (and terminal snapshots taken before usage was attached)
        # may not carry it; never invent a zero in that case, just read it.
        usage = _goal_usage(settings, iterations)
    usage_phrase = ags.usage_summary_phrase(usage)
    rounds_line = f"跑了 {rounds_total} 轮，通过 {rounds_passed} 轮，{elapsed_zh}"
    if usage_phrase:
        rounds_line += f"，{usage_phrase}"

    lines: list[str] = [
        f"{scope['repo_name']} 的目标结束了：{label}。",
        f"{rounds_line}。",
    ]

    passed_titles: list[str] = []
    for it in iterations:
        if bool(it.get("passed")) or it.get("decision") == DECISION_ACHIEVED:
            rt = str(it.get("round_title") or "").strip()
            if rt:
                passed_titles.append(rt)
    for rt in passed_titles[-MAX_FINISH_REPORT_BULLETS:]:
        lines.append(f"- {rt}")

    if eff_state == GOAL_FAILED and stop_reason:
        lines.append(f"原因：{_clip_report_detail(stop_reason)}")

    if _repo_uses_check_script(settings, goal):
        check_status = _last_round_check_script_status(settings, iterations)
        lines.append(_CHECK_SCRIPT_STATUS_LINES[check_status])

    if scope["commits_ahead"] > 0 and scope["branch"]:
        lines.append(f"改动在工作目录 {scope['branch']}，还没有合并到主分支。")
    else:
        lines.append("没有产生改动。")

    try:
        lines.extend(_integrity_report_lines(settings, goal, eff_state))
    except Exception:
        log.debug("integrity report section skipped", exc_info=True)

    return "\n".join(lines), scope


def build_finish_report_text(
    settings: Any,
    goal: dict[str, Any],
    *,
    state: str | None = None,
) -> str:
    """Build the plain Simplified-Chinese finish report shared by web chat and notifications."""
    text, _scope = _build_finish_report_bundle(settings, goal, state=state)
    return text


def _default_report_session_id() -> str:
    from conveyor.agents import agents
    return agents.session_id_for(agents.DEFAULT_AGENT_ID)


def _claim_finish_report(settings: Any, goal_id: str, session_id: str) -> bool:
    if settings is None or not goal_id:
        return False
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_GOAL_REPORTS_SCHEMA_SQL)
        cur = conn.execute(
            """INSERT OR IGNORE INTO supervisor_goal_reports
               (goal_id, session_id, card_id, created_at)
               VALUES (?, ?, '', ?)""",
            (goal_id, session_id, _utc_now()),
        )
        claimed = cur.rowcount == 1
        conn.commit()
        return claimed
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def _record_finish_report_card(settings: Any, goal_id: str, card_id: str) -> None:
    if settings is None or not goal_id or not card_id:
        return
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE supervisor_goal_reports SET card_id = ? WHERE goal_id = ?",
            (card_id, goal_id),
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()


def _report_target_session_id(goal: dict[str, Any]) -> str:
    return str(goal.get("origin_session_id") or "").strip() or _default_report_session_id()


def _resolve_repo_name(settings: Any, goal: dict[str, Any]) -> str:
    repo_name = str(goal.get("repo_name") or "").strip()
    if repo_name:
        return repo_name
    repo_id = str(goal.get("repo_id") or "").strip()
    if settings is not None and getattr(settings, "codex_memory_root", "") and repo_id:
        try:
            conn = svc._connect(settings)
            try:
                repo_row = conn.execute(
                    "SELECT name FROM supervisor_repositories WHERE id = ?",
                    (repo_id,),
                ).fetchone()
            finally:
                conn.close()
            if repo_row is not None:
                repo_name = str(repo_row["name"] or "").strip()
        except Exception:
            pass
    return repo_name or str(goal.get("title") or "").strip() or "当前项目"


def _format_digest_remaining_zh(deadline_dt: datetime, now_dt: datetime) -> str:
    rem_seconds = max(0, int((deadline_dt - now_dt).total_seconds()))
    if rem_seconds < 60:
        return "还剩不到 1 分钟"
    rem_mins = math.ceil(rem_seconds / 60)
    if rem_mins < 60:
        return f"还剩约 {rem_mins} 分钟"
    hours, mins = divmod(rem_mins, 60)
    if mins == 0:
        return f"还剩约 {hours} 小时"
    return f"还剩约 {hours} 小时 {mins} 分"


def _digest_usage_line(
    settings: Any,
    goal: dict[str, Any],
    iterations: list[dict[str, Any]],
) -> str:
    usage = goal.get("usage")
    if not isinstance(usage, dict):
        usage = _goal_usage(settings, iterations)
    if not isinstance(usage, dict) or int(usage.get("runs_with_usage") or 0) <= 0:
        return ""
    phrase = ags.usage_summary_phrase(usage)
    if not phrase:
        return ""
    if phrase.startswith("用了"):
        return f"已用{phrase[2:]}。"
    return f"{phrase}。"


def build_progress_digest_text(
    settings: Any,
    goal: dict[str, Any],
    iterations: list[dict[str, Any]] | None = None,
    *,
    now: datetime | None = None,
) -> str:
    """Build one short Simplified-Chinese progress digest for a running time-boxed goal."""
    now_dt = now or store._now()
    iters = iterations if iterations is not None else _resolve_report_iterations(settings, goal)
    completed = [it for it in iters if _iteration_completed(it)]
    rounds_total = len(completed)
    rounds_passed = sum(
        1 for it in completed
        if bool(it.get("passed")) or it.get("decision") == DECISION_ACHIEVED
    )

    repo_name = _resolve_repo_name(settings, goal)
    start_dt = _parse_utc(goal.get("created_at"))
    if start_dt is None:
        elapsed_phrase = "已经不到 1 分钟"
    else:
        hm = _format_zh_hm(max(0, int((now_dt - start_dt).total_seconds())))
        elapsed_phrase = "已经不到 1 分钟" if hm == "不到 1 分钟" else f"已经 {hm}"

    parts = [elapsed_phrase, f"跑了 {rounds_total} 轮、通过 {rounds_passed} 轮"]
    deadline_dt = _parse_utc(goal.get("deadline_at"))
    if deadline_dt is not None:
        parts.append(_format_digest_remaining_zh(deadline_dt, now_dt))

    head = f"{repo_name} 还在跑：{'，'.join(parts)}。"

    last_three_failed = len(completed) >= 3 and all(
        not (bool(it.get("passed")) or it.get("decision") == DECISION_ACHIEVED)
        for it in completed[-3:]
    )
    if last_three_failed:
        body = f"{head}最近 3 轮都没通过检查，正在继续修。"
    else:
        passed_titles = [
            str(it.get("round_title") or "").strip()
            for it in completed
            if (bool(it.get("passed")) or it.get("decision") == DECISION_ACHIEVED)
            and str(it.get("round_title") or "").strip()
        ]
        recent_titles = passed_titles[-DIGEST_RECENT_TITLES:]
        if recent_titles:
            body = f"{head}最近完成：{'、'.join(recent_titles)}。"
        else:
            body = head

    usage_line = _digest_usage_line(settings, goal, completed)
    if usage_line:
        return f"{body}\n{usage_line}"
    return body


def _claim_progress_digest(
    settings: Any,
    goal_id: str,
    *,
    digest_at: str,
    rounds: int,
) -> bool:
    if settings is None or not goal_id or rounds <= 0:
        return False
    conn = _connect(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """UPDATE supervisor_goals
               SET last_digest_at = ?, last_digest_rounds = ?
               WHERE id = ?
                 AND state = ?
                 AND deadline_at IS NOT NULL
                 AND TRIM(deadline_at) != ''
                 AND COALESCE(last_digest_rounds, 0) < ?""",
            (digest_at, int(rounds), goal_id, GOAL_RUNNING, int(rounds)),
        )
        claimed = cur.rowcount == 1
        conn.commit()
        return claimed
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        conn.close()


def _maybe_post_progress_digest(
    settings: Any,
    goal: dict[str, Any],
    iterations: list[dict[str, Any]],
) -> bool:
    """Post a short progress digest when a running time-boxed goal hits 3 rounds or 60 minutes."""
    if settings is None or not isinstance(goal, dict):
        return False
    if not getattr(settings, "codex_memory_root", "") or not digests_enabled(settings):
        return False
    goal_id = str(goal.get("id") or "").strip()
    if not goal_id or str(goal.get("state") or "") != GOAL_RUNNING:
        return False
    now_dt = store._now()
    deadline_dt = _parse_utc(goal.get("deadline_at"))
    if deadline_dt is None or now_dt >= deadline_dt:
        return False

    completed = [it for it in iterations if _iteration_completed(it)]
    completed_rounds = len(completed)
    last_rounds = int(goal.get("last_digest_rounds") or 0)
    if completed_rounds <= last_rounds:
        return False

    baseline_at = _parse_utc(goal.get("last_digest_at")) or _parse_utc(goal.get("created_at"))
    elapsed_since_last = (now_dt - baseline_at).total_seconds() if baseline_at is not None else 0.0
    if (completed_rounds - last_rounds) < DIGEST_EVERY_ROUNDS and elapsed_since_last < DIGEST_INTERVAL_SECONDS:
        return False

    digest_at = _format_utc(now_dt)
    if not _claim_progress_digest(settings, goal_id, digest_at=digest_at, rounds=completed_rounds):
        return False

    text = build_progress_digest_text(settings, goal, completed, now=now_dt)
    target_session_id = _report_target_session_id(goal)
    try:
        from conveyor.agents.intents import goal_reports

        goal_reports.post_goal_progress_digest(
            settings,
            session_id=target_session_id,
            text=text,
        )
    except Exception:
        log.warning("goal %s: failed to post progress digest", goal_id, exc_info=True)

    notify_goal_digest(settings, goal, text, rounds=completed_rounds, digest_at=digest_at)
    return True


def _on_goal_terminal(settings: Any, goal: dict[str, Any]) -> None:
    """Post the finish report once to the origin (or default main) web-chat session."""
    if settings is None or not isinstance(goal, dict):
        return
    if not getattr(settings, "codex_memory_root", ""):
        return
    goal_id = str(goal.get("id") or "").strip()
    state = str(goal.get("state") or "").strip()
    if not goal_id or state not in GOAL_TERMINAL_STATES:
        return
    target_session_id = _report_target_session_id(goal)
    if not _claim_finish_report(settings, goal_id, target_session_id):
        return
    try:
        from conveyor.agents.intents import goal_reports

        report_text, scope = _build_finish_report_bundle(settings, goal, state=state)
        card = goal_reports.post_goal_finish_report(
            settings,
            session_id=target_session_id,
            report_text=report_text,
            goal_id=goal_id,
            repo_id=scope["repo_id"],
            worktree_id=scope["worktree_id"],
            source_branch=scope["branch"],
            target_branch=scope["target_branch"],
            outcome=str(goal.get("outcome") or ""),
        )
        if isinstance(card, dict) and card.get("id"):
            _record_finish_report_card(settings, goal_id, str(card["id"]))
    except Exception:
        log.warning("goal %s: failed to post finish report", goal_id, exc_info=True)


def post_finish_report(settings: Any, goal: dict[str, Any]) -> None:
    """Idempotently post the goal finish report to web chat."""
    _on_goal_terminal(settings, goal)
