from __future__ import annotations

import json
import logging
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc
from conveyor.core.redaction import redact_text, truncate

from .constants import (
    CHECK_SCRIPT_PROMPT_NOTE,
    DECISION_ACHIEVED,
    FIRST_ITERATION_NOTE,
    GOAL_MODE_CONTINUOUS,
    GOAL_MODE_OUTCOME,
    MAX_EVAL_EXCERPT_CHARS,
    MAX_EVAL_ITERATIONS,
    MAX_PASSED_ROUND_TITLES_IN_PROMPT,
)

log = logging.getLogger("conveyor.supervisor_goals")

# ---------------------------------------------------------------------------
# Task creation / dispatch through the existing service functions
# ---------------------------------------------------------------------------

def _repo_uses_check_script(settings: Any, goal: dict[str, Any] | None) -> bool:
    if settings is None or not isinstance(goal, dict):
        return False
    repo_id = str(goal.get("repo_id") or "").strip()
    if not repo_id:
        return False
    try:
        from conveyor.agents import supervisor_validation

        info = supervisor_validation.get_repo_validation(settings, repo_id)
    except Exception:
        return False
    effective = info.get("effective") or []
    return any(
        isinstance(item, dict)
        and (
            item.get("name") == "check-script"
            or tuple(item.get("argv") or ()) == ("sh", "scripts/check.sh")
        )
        for item in effective
    )


def _append_check_script_note(
    raw: str,
    *,
    settings: Any = None,
    goal: dict[str, Any] | None = None,
) -> str:
    if not _repo_uses_check_script(settings, goal):
        return truncate(raw, svc.MAX_GOAL_CHARS)
    suffix = f"\n\n{CHECK_SCRIPT_PROMPT_NOTE}"
    body_budget = max(0, svc.MAX_GOAL_CHARS - len(suffix))
    body = truncate(raw, body_budget) if len(raw) > body_budget else raw
    return truncate(f"{body}{suffix}", svc.MAX_GOAL_CHARS)


def _first_iteration_prompt(goal: dict[str, Any], *, settings: Any = None) -> str:
    raw = f"{goal['outcome']}\n\n{FIRST_ITERATION_NOTE}"
    return _append_check_script_note(raw, settings=settings, goal=goal)


def _continuation_prompt(
    goal: dict[str, Any],
    n: int,
    next_prompt: str,
    *,
    settings: Any = None,
) -> str:
    raw = f"这是目标「{goal['title']}」的第 {n} 轮。目标：{goal['outcome']}\n\n本轮要做：{next_prompt}"
    return _append_check_script_note(raw, settings=settings, goal=goal)


def _continuous_next_prompt(
    goal: dict[str, Any],
    n: int,
    iterations: list[dict[str, Any]],
    next_suggestion: str = "",
    *,
    settings: Any = None,
) -> str:
    """Build next-round prompt in continuous mode, listing passed improvements."""
    passed_items = [
        it for it in iterations
        if bool(it.get("passed")) or it.get("decision") == DECISION_ACHIEVED
    ]
    lines: list[str] = []
    for item in passed_items[-MAX_PASSED_ROUND_TITLES_IN_PROMPT:]:
        title = str(item.get("round_title") or "").strip() or f"第 {item['n']} 轮改进"
        lines.append(f"- 第 {item['n']} 轮：{title}")

    suggestion = str(next_suggestion or "").strip()
    if suggestion:
        action = (
            f"{suggestion}\n"
            "请保持本轮改动聚焦（只做一个小而有价值的改进，确保所有检查和测试通过）。"
        )
    else:
        action = (
            "请基于已完成的改进，评估当前项目状态并完成下一个最值得做的小改进（持续向目标推进）。"
            "每轮只做一个清晰的小改进，并确保所有测试和检查通过。"
        )

    header = f"这是目标「{goal['title']}」的第 {n} 轮。目标：{goal['outcome']}\n\n"
    footer = f"本轮要做：{action}"
    done_block = (
        "已完成改进（请勿重复，继续做下一个有价值的改进）：\n"
        + "\n".join(lines)
        + "\n\n"
        if lines
        else ""
    )
    suffix = f"\n\n{CHECK_SCRIPT_PROMPT_NOTE}" if _repo_uses_check_script(settings, goal) else ""
    # Keep header + done_block + footer + suffix within svc.MAX_GOAL_CHARS while preserving footer and suffix.
    budget_for_done = svc.MAX_GOAL_CHARS - len(header) - len(footer) - len(suffix)
    if len(done_block) > max(0, budget_for_done):
        done_block = truncate(done_block, max(0, budget_for_done - 2)) + "\n\n"
    raw = f"{header}{done_block}{footer}{suffix}"
    return truncate(raw, svc.MAX_GOAL_CHARS)


def _reply_prompt(
    goal: dict[str, Any],
    n: int,
    base_next_prompt: str,
    message: str,
    *,
    settings: Any = None,
) -> str:
    """Prompt for the iteration started by an operator reply: the evaluator's last
    `next_prompt` (when there is one) plus the operator's own clarification."""
    header = f"这是目标「{goal['title']}」的第 {n} 轮。目标：{goal['outcome']}\n\n"
    if base_next_prompt:
        raw = f"{header}本轮要做：{base_next_prompt}\n\n用户补充：{message}"
    else:
        raw = f"{header}本轮要做：请按用户下面的补充继续。\n\n用户补充：{message}"
    return _append_check_script_note(raw, settings=settings, goal=goal)


def _extend_prompt(
    goal: dict[str, Any],
    n: int,
    base_next_prompt: str,
    message: str,
    *,
    settings: Any = None,
) -> str:
    """Prompt for the iteration started by `extend_goal`: builds on the evaluator's
    last `next_prompt` (if any) plus `用户补充：<message>` when given."""
    header = f"这是目标「{goal['title']}」的第 {n} 轮。目标：{goal['outcome']}\n\n"
    if base_next_prompt and message:
        raw = f"{header}本轮要做：{base_next_prompt}\n\n用户补充：{message}"
    elif base_next_prompt:
        raw = f"{header}本轮要做：{base_next_prompt}"
    elif message:
        raw = f"{header}本轮要做：请按用户下面的补充继续。\n\n用户补充：{message}"
    else:
        raw = f"{header}本轮要做：请基于前面的进展继续推进，完成目标。"
    return _append_check_script_note(raw, settings=settings, goal=goal)


# ---------------------------------------------------------------------------
# Evaluation (coordinator chat model proposes; code decides)
# ---------------------------------------------------------------------------

def _bounded(text: str, limit: int = MAX_EVAL_EXCERPT_CHARS) -> str:
    return truncate(redact_text(str(text or "")), limit)


def _summary_has_live_acceptance(summary_text: str) -> bool:
    """True when summary() printed a current pass/fail, not 已失效."""
    for line in summary_text.splitlines():
        if line.startswith("验收: 通过 @") or line.startswith("验收: 未通过 @"):
            return True
    return False


def _task_evidence_excerpt(settings: Any, task_id: str) -> str:
    """Bounded (<=3000 chars) excerpt of task summary / acceptance / reviewer issues."""
    parts: list[str] = []
    # A lookup error drops summary and acceptance together. None is only a
    # snapshot: summary() may recheck it, and this block must follow that.
    failed: Any = object()
    acceptance: Any = failed
    summary_text = ""
    try:
        acceptance = ags.effective_acceptance(settings, task_id)
    except Exception:
        pass
    if acceptance is not failed:
        try:
            summary_text = ags.summary(settings, task_id, acceptance=acceptance) or ""
            if summary_text:
                parts.append(f"任务摘要:\n{summary_text}")
        except Exception:
            summary_text = ""
    try:
        task = ags.get_task(settings, task_id) or {}
        meta = task.get("metadata") or {}
        if meta.get("changed_files"):
            parts.append("改动文件: " + ", ".join(str(f) for f in list(meta["changed_files"])[:30]))
        if task.get("error"):
            parts.append(f"任务错误: {task['error']}")
    except Exception:
        pass
    if acceptance is not failed:
        try:
            acc = acceptance
            stale = acc is None
            if stale and _summary_has_live_acceptance(summary_text):
                acc = ags.effective_acceptance(settings, task_id)
                # Summary already printed a live verdict; do not call it stale.
                stale = False
            elif stale:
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
    return _bounded("\n\n".join(parts))


def _build_eval_prompt(
    goal: dict[str, Any],
    iterations: list[dict[str, Any]],
    settings: Any,
    retry_message: str | None = None,
) -> str:
    from .reports import _integrity_prompt_lines
    is_continuous = str(goal.get("mode") or GOAL_MODE_OUTCOME) == GOAL_MODE_CONTINUOUS
    lines: list[str] = [
        "你是 Conveyor Agent Supervisor 的目标评估器（coordinator）。",
        "请根据「目标」和「历史轮次」判断最新一轮的结果并决定下一步。",
        "只输出一个 JSON 对象：不要输出任何解释文字，不要使用 Markdown 代码块。",
        'JSON 字段：{"decision": "continue"|"achieved"|"ask_user"|"give_up", '
        '"reason": "...", "next_prompt": "...", "question": "...", "summary": "...", '
        '"round_title": "...", "lessons": ["..."]}',
        "- decision=achieved 仅当最新一轮任务状态为 completed 且本轮检查/验收确实通过；",
        "- decision=continue 必须在 next_prompt 里给出下一轮的具体中文指令；",
        "- decision=ask_user 必须在 question 里给出需要用户决策的中文问题；",
        "- decision=give_up 表示目标无法达成，reason 说明原因；",
        "- round_title 是一句简短中文（<=40字），概括最新一轮完成了什么改进（仅当本轮通过时填写）；",
        "- summary 是一段中文进展摘要（当前进展、还差什么）；",
        "- lessons（可选）：最多 3 条简短字符串（每条 <= 200 字），记录本轮学到的关于这个仓库的长期事实（测试怎么跑、代码约定、常见坑），不要写任务进度。",
        "",
        f"目标标题：{goal['title']}",
        f"运行模式：{'持续改进（每次通过检查后继续做下一个最有价值的小改进，直到截止时间）' if is_continuous else '达标即停'}",
    ]
    try:
        lines.extend(_integrity_prompt_lines(settings, goal))
    except Exception:
        log.debug("integrity prompt section skipped", exc_info=True)
    if retry_message:
        lines.append("")
        lines.append("--- 评估出错，请重试 ---")
        lines.append(retry_message)
        lines.append("-------------------------")

    if goal.get("deadline_at"):
        lines.append(f"截止时间（UTC）：{goal['deadline_at']}")
    lines.extend([
        f"最大轮次：{goal['max_iterations']}（已用 {len(iterations)} 轮）",
        "目标（用户期望的结果）：",
        goal["outcome"],
        "",
        "历史轮次：",
    ])
    for item in iterations[-MAX_EVAL_ITERATIONS:]:
        n = item["n"]
        lines.append(f"--- 第 {n} 轮 ---")
        lines.append("本轮指令：")
        lines.append(_bounded(item["prompt"], MAX_EVAL_EXCERPT_CHARS))
        if item["task_id"]:
            task = ags.get_task(settings, item["task_id"]) or {}
            lines.append(
                f"任务状态：{task.get('state') or '(未知)'} / 阶段：{task.get('stage') or '(未知)'}"
            )
            excerpt = _task_evidence_excerpt(settings, item["task_id"])
            if excerpt:
                lines.append(excerpt)
        else:
            lines.append("任务状态：尚未派发")
        lines.append("")
    return "\n".join(lines)
