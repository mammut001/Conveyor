from __future__ import annotations

from typing import Any

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import supervisor_service as svc
from conveyor.core.redaction import truncate

from .constants import (
    CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT,
    DECISION_ACHIEVED,
    DECISION_ASK_USER,
    DECISION_CONTINUE,
    DECISION_GIVE_UP,
    EVALUATOR_UNAVAILABLE_QUESTION,
    GOAL_ACHIEVED,
    GOAL_FAILED,
    GOAL_MODE_CONTINUOUS,
    GOAL_MODE_OUTCOME,
    GOAL_RUNNING,
    GOAL_STOPPED,
    GOAL_WAITING_USER,
    MAX_NEXT_PROMPT_CHARS,
    NEEDS_VALIDATION_QUESTION,
    NO_NEXT_PROMPT_QUESTION,
)
from .evaluator import (
    _ask_evaluator,
    _completion_is_current,
    _derive_round_title,
    _normalize_decision,
    _stage_eval_fields,
    _to_thread,
)
from .failures import (
    _INFRA_ERROR_KINDS,
    _INFRA_EXECUTION_SUBTYPES,
    _NON_INFRA_ERROR_KINDS,
    _NON_RUNTIME_SUPERVISOR_MARKERS,
    _RUNTIME_ERROR_MARKERS,
    _continuous_failures_question,
    _execution_is_infra_failure,
    _is_infrastructure_failure,
    _last_failure_reason,
    _latest_round_has_failed_validation,
)
from .lessons import (
    _store_goal_lessons,
    log,
)
from .lifecycle import (
    _fail_goal,
    _finish_deadline,
    _finish_goal,
)
from .quota import (
    _maybe_handle_quota_failure,
)
from .store import (
    _claim_iteration,
    _deadline_passed,
    _update_goal,
    _utc_now,
)
from .transitions import (
    _STALE_ACCEPTANCE_NEXT,
    _STALE_ACCEPTANCE_REASON,
    _advance_to_next_iteration_or_stop,
    _reapply_decision,
)
from . import api
from . import store

def _apply_evaluation_decision(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    iteration: dict[str, Any],
    iterations: list[dict[str, Any]],
    task: dict[str, Any],
    decision: dict[str, Any],
) -> None:
    goal_id = str(goal["id"])
    n = int(iteration["n"])
    task_id = str(iteration["task_id"])
    state = str(task.get("state") or "")
    stage = str(task.get("stage") or "")

    # The operator may have stopped / resolved the goal while we were evaluating.
    fresh_goal = store._get_goal_row(settings, goal_id)
    if str(fresh_goal.get("state") or "") != GOAL_RUNNING:
        store._record_decision(
            settings, goal_id, n,
            decision="", reason="评估期间目标状态已变化，本轮结论已丢弃", task_state=state,
        )
        return

    # Re-read the task: it may have been cancelled while the evaluator was running.
    fresh = ags.get_task(settings, task_id) or {}
    fresh_state = str(fresh.get("state") or "") or state
    fresh_stage = str(fresh.get("stage") or "") or stage
    state, stage = fresh_state, fresh_stage

    is_continuous = str(fresh_goal.get("mode") or GOAL_MODE_OUTCOME) == GOAL_MODE_CONTINUOUS
    summary = decision.get("summary") or f"第 {n} 轮已结束，任务状态：{state}。"

    # ---- hard rules enforced in code, never trusted from the model -------
    if state == "cancelled":
        # No evaluator decision is recorded: the round never produced a result.
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings, goal_id, n,
            decision="", reason="本轮任务已被取消，未产生评估结论", task_state=state,
        )
        _finish_goal(
            settings, goal, GOAL_STOPPED,
            summary=summary,
            stop_reason="本轮任务被取消，目标已停止",
        )
        return

    if state == "waiting_user":
        if _deadline_passed(fresh_goal):
            _stage_eval_fields(settings, goal_id, summary=summary)
            store._record_decision(
                settings, goal_id, n,
                decision=DECISION_CONTINUE, reason="已到截止时间", task_state=state, passed=False,
            )
            _finish_deadline(settings, fresh_goal, store._iterations(settings, goal_id))
            return
        if stage == "needs_validation":
            question = NEEDS_VALIDATION_QUESTION
        else:
            question = decision["question"] or (
                f"第 {n} 轮的任务在等待用户处理（阶段：{stage or 'waiting_user'}）。"
                "请检查结果后告诉我是否达成，或者还要改什么。"
            )
        _stage_eval_fields(settings, goal_id, summary=summary, question=question)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason=question, task_state=state,
        )
        _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        return

    if not decision["decision"]:
        if _deadline_passed(fresh_goal):
            _stage_eval_fields(settings, goal_id, summary=summary)
            store._record_decision(
                settings, goal_id, n,
                decision=DECISION_CONTINUE, reason="已到截止时间", task_state=state, passed=False,
            )
            _finish_deadline(settings, fresh_goal, store._iterations(settings, goal_id))
            return
        # Parse failure / chat unavailable / unusable decision payload.
        # Mark as unparseable for streak logic, but ask user if it's an outcome goal.
        decision = _normalize_decision({"decision": DECISION_ASK_USER, "reason": "evaluator_unparseable"})
        question = EVALUATOR_UNAVAILABLE_QUESTION
        _stage_eval_fields(settings, goal_id, summary=summary, question=question)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason="评估器无法给出可用的判断", task_state=state,
        )
        if not is_continuous:
            _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        else:
            # For continuous goals, continue despite unparseable evaluator.
            # Infra failure, not counted in failure streak.
            _advance_to_next_iteration_or_stop(server, settings, fresh_goal, next_n=n + 1, summary=summary,
                                               next_prompt="评估器解析失败，自动重试。", iterations=store._iterations(settings, goal_id),
                                               round_passed=False)
        return

    if decision["decision"] == DECISION_ACHIEVED and state != "completed":
        # Downgrade: only a genuinely completed task may count as achieved.
        downgrade_reason = decision["reason"] or (
            f"模型判断已达成，但本轮任务状态是 {state}（不是 completed），已降级处理。"
        )
        decision = dict(decision)
        decision["decision"] = DECISION_CONTINUE
        decision["reason"] = downgrade_reason

    if decision["decision"] == DECISION_ACHIEVED and not _completion_is_current(settings, task_id):
        decision = dict(decision)
        decision["decision"] = DECISION_CONTINUE
        decision["reason"] = _STALE_ACCEPTANCE_REASON
        decision["summary"] = _STALE_ACCEPTANCE_REASON
        decision["next_prompt"] = _STALE_ACCEPTANCE_NEXT
        summary = _STALE_ACCEPTANCE_REASON

    round_passed = state == "completed" and decision["decision"] in (DECISION_ACHIEVED, DECISION_CONTINUE)
    round_title = _derive_round_title(decision, iteration, fresh or task, n) if round_passed else ""

    infra_failure = False
    if not round_passed and state in ("failed", "blocked"):
        infra_failure = _is_infrastructure_failure(settings, fresh or task) or "evaluator_unparseable" in decision["reason"]

    if round_passed:
        consec_failures = 0
    elif infra_failure:
        consec_failures = int(fresh_goal.get("consecutive_failures") or 0)
    elif state in ("failed", "blocked") or (state != "completed" and decision["decision"] != DECISION_ASK_USER):
        consec_failures = int(fresh_goal.get("consecutive_failures") or 0) + 1
    else:
        consec_failures = int(fresh_goal.get("consecutive_failures") or 0)
    _update_goal(settings, goal_id, consecutive_failures=consec_failures, updated_at=_utc_now())

    if decision["decision"] == DECISION_ACHIEVED and not is_continuous:
        reason = decision["reason"] or "评估器判断目标已达成"
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ACHIEVED, reason=reason, task_state=state,
            passed=True, round_title=round_title,
        )
        # Recheck the snapshot after persisting the decision as well.  A crash
        # or concurrent edit in this window uses the same recovery path.
        recorded = dict(iteration, decision=DECISION_ACHIEVED, decision_reason=reason,
                        task_final_state=state)
        _reapply_decision(server, settings, goal, recorded, iterations)
        if store._get_goal_row(settings, goal_id)["state"] == GOAL_ACHIEVED:
            _store_goal_lessons(settings, goal, decision.get("lessons"))
        return

    if _deadline_passed(fresh_goal):
        stored_decision = (
            DECISION_ACHIEVED if (decision["decision"] == DECISION_ACHIEVED and is_continuous) else DECISION_CONTINUE
        )
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings,
            goal_id,
            n,
            decision=stored_decision,
            reason=decision["reason"] or "已到截止时间",
            task_state=state,
            passed=round_passed,
            round_title=round_title,
        )
        if round_passed and is_continuous:
            _store_goal_lessons(settings, goal, decision.get("lessons"))
        _finish_deadline(settings, fresh_goal, store._iterations(settings, goal_id))
        return

    if is_continuous and not round_passed and consec_failures >= CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT and decision["decision"] != DECISION_ASK_USER:
        next_suggestion = decision["next_prompt"].strip()
        streak_question = _continuous_failures_question(settings, fresh or task, decision)
        _stage_eval_fields(
            settings,
            goal_id,
            summary=summary,
            question=streak_question,
            last_next_prompt=next_suggestion if next_suggestion else None,
        )
        store._record_decision(
            settings,
            goal_id,
            n,
            decision=DECISION_ASK_USER,
            reason=f"连续 {consec_failures} 轮未通过检查，暂停等待用户指导",
            task_state=state,
            passed=False,
        )
        _finish_goal(
            settings,
            goal,
            GOAL_WAITING_USER,
            summary=summary,
            question=streak_question,
        )
        return

    if decision["decision"] == DECISION_GIVE_UP:
        reason = decision["reason"] or "评估器判断目标无法达成"
        _stage_eval_fields(settings, goal_id, summary=summary)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_GIVE_UP, reason=reason, task_state=state, passed=False,
        )
        if decision["next_prompt"].strip() and len(decision["next_prompt"].strip()) <= MAX_NEXT_PROMPT_CHARS:
            _update_goal(settings, goal_id, last_next_prompt=decision["next_prompt"].strip())
        _finish_goal(
            settings, goal, GOAL_FAILED,
            summary=summary,
            stop_reason=reason,
        )
        return

    if decision["decision"] == DECISION_ASK_USER:
        question = decision["question"] or (
            "评估器需要你确认这一轮的结果，请检查后告诉我是否达成或还要改什么。"
        )
        next_suggestion = decision["next_prompt"].strip()
        _stage_eval_fields(
            settings,
            goal_id,
            summary=summary,
            question=question,
            last_next_prompt=next_suggestion if next_suggestion else None,
        )
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason=decision["reason"] or question,
            task_state=state, passed=round_passed, round_title=round_title,
        )
        # Keep the evaluator's suggestion so an operator reply can build on it.
        if next_suggestion:
            _update_goal(settings, goal_id, last_next_prompt=next_suggestion)
        _finish_goal(settings, goal, GOAL_WAITING_USER, summary=summary, question=question)
        return

    # decision == continue (or achieved in continuous mode: keep improving!)
    used = len(iterations)
    max_iterations = int(fresh_goal["max_iterations"])
    next_prompt = decision["next_prompt"].strip()
    if len(next_prompt) > MAX_NEXT_PROMPT_CHARS:
        next_prompt = ""
    if infra_failure and not next_prompt:
        next_prompt = "上一轮因为执行器或运行环境异常未能完成，请重试并继续完成上一轮的工作。"

    if not (is_continuous and round_passed) and used < max_iterations and not _deadline_passed(fresh_goal) and not next_prompt:
        _stage_eval_fields(settings, goal_id, summary=summary, question=NO_NEXT_PROMPT_QUESTION)
        store._record_decision(
            settings, goal_id, n,
            decision=DECISION_ASK_USER, reason="continue 缺少可用的 next_prompt",
            task_state=state, passed=round_passed, round_title=round_title,
        )
        _finish_goal(
            settings, goal, GOAL_WAITING_USER,
            summary=summary,
            question=NO_NEXT_PROMPT_QUESTION,
        )
        return

    stored_decision = (
        DECISION_ACHIEVED if (decision["decision"] == DECISION_ACHIEVED and is_continuous) else DECISION_CONTINUE
    )
    _stage_eval_fields(
        settings,
        goal_id,
        summary=summary,
        last_next_prompt=next_prompt if (used < max_iterations and next_prompt) else None,
    )
    store._record_decision(
        settings, goal_id, n,
        decision=stored_decision,
        reason=decision["reason"] or ("本轮改进已通过检查，继续下一轮改进" if round_passed and is_continuous else ""),
        task_state=state,
        passed=round_passed,
        round_title=round_title,
    )
    if round_passed and is_continuous:
        _store_goal_lessons(settings, goal, decision.get("lessons"))

    updated_iterations = store._iterations(settings, goal_id)
    _advance_to_next_iteration_or_stop(
        server,
        settings,
        fresh_goal,
        next_n=n + 1,
        summary=summary,
        next_prompt=next_prompt,
        iterations=updated_iterations,
        round_passed=round_passed,
    )


async def _evaluate_iteration(
    server: Any,
    settings: Any,
    goal: dict[str, Any],
    iteration: dict[str, Any],
    iterations: list[dict[str, Any]],
    task: dict[str, Any],
) -> None:
    goal_id = goal["id"]
    n = int(iteration["n"])
    task_id = str(iteration["task_id"])

    claimed = await _to_thread(_claim_iteration, settings, goal_id, n)
    if not claimed:
        return  # another tick owns it, or it was already evaluated

    handled_quota = await _to_thread(
        _maybe_handle_quota_failure, server, settings, goal, iteration, iterations, task
    )
    if handled_quota:
        return

    try:
        repo_path, wt_path, _managed = await _to_thread(api._scope_paths, settings, goal)
    except svc.SupervisorServiceError as exc:
        await _to_thread(_fail_goal, settings, goal, str(exc.message))
        return

    decision = await _ask_evaluator(
        settings,
        goal,
        iterations,
        worktree_path=wt_path,
        repo_path=repo_path,
        task_id=task_id,
    )

    # Retry logic
    retry_count = 0
    while not decision.get("decision") and retry_count < 2:
        retry_count += 1
        raw_output = decision.get("_raw_output") or ""
        retry_message = (
            "Your previous reply could not be parsed as the required JSON decision. "
            "Reply with ONLY the JSON object with keys decision, reason, next_prompt, question, summary "
            "(decision is one of achieved, continue, give_up, ask_user). "
            f"Previous reply: {truncate(raw_output, 2000)}"
        )
        decision = await _ask_evaluator(
            settings,
            goal,
            iterations,
            worktree_path=wt_path,
            repo_path=repo_path,
            task_id=task_id,
            retry_message=retry_message,
        )

    # Fallback for continuous goals
    is_continuous = str(goal.get("mode") or GOAL_MODE_OUTCOME) == GOAL_MODE_CONTINUOUS
    if not decision.get("decision") and is_continuous:
        state = str(task.get("state") or "")
        passed = state == "completed" and _completion_is_current(settings, task_id)
        
        reason = "evaluator_unparseable: 评估器没给出可用判断，按验收通过继续下一轮" if passed else "evaluator_unparseable: 评估器没给出可用判断，按失败轮次继续"
        decision = _normalize_decision({
            "decision": DECISION_CONTINUE,
            "reason": reason,
            "summary": f"评估器无响应，按自动逻辑处理，状态：{state}",
            "next_prompt": "上一轮评估器无法解析，根据自动兜底策略进入下一轮。"
        })
        # Add metadata for failure classification
        # Need to record this somewhere so _is_infrastructure_failure sees it.
        # I will use the reason or a special flag if I could, but I can only pass decision dict.
        # Maybe I can add it to the reason and parse it in _is_infrastructure_failure?

    await _to_thread(
        _apply_evaluation_decision,
        server,
        settings,
        goal,
        iteration,
        iterations,
        task,
        decision,
    )
