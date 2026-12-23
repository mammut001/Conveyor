"""desktop_computer_loop.py — the Codex action loop engine (P5.6).

``run_computer_loop`` is the single shared core used by both the real
``/computer_task`` path and the smoke suite. It is deliberately
backend- and planner-agnostic so it can be exercised end-to-end with a
``ScriptedPlanner`` + ``FakeComputerBackend`` and zero network/Cua.

Safety enforced here (see docs/desktop_security.md):
- The task must be created already; the caller gates on enabled +
  direct mode. The loop additionally re-checks the task is still
  running each step (so ``/computer_stop`` takes effect), and that
  direct mode is still active (so an operator disarm or an expired arm
  TTL stops a task that is already running).
- Every action is allow-listed (``is_action_allowed``) and scanned for
  blocked keywords (``contains_blocked_keyword``). Either hit stops
  the task and records why.
- Human takeover owns the GUI exclusively: while a takeover session is
  open the loop performs no observe/click/type/hotkey action and waits
  for the operator to complete or cancel the handoff.
- ``max_steps`` / ``max_seconds`` hard caps; human-owned pause time does
  not consume the automation wall-clock budget.
- Typed text / hotkey payloads are redacted before they enter the
  trajectory (``redact_computer_action``).
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

from conveyor.core.config import Settings
from conveyor.desktop.desktop_computer_planner import (
    pop_thought,
    infer_target_app,
    goal_needs_browser,
    is_observe_only_goal,
    maybe_followup_label_action,
    maybe_observe_only_action,
    maybe_simple_digit_action,
    resolve_clicked_label,
)
from conveyor.desktop.desktop_computer_requests import (
    append_trajectory,
    contains_blocked_keyword,
    create_computer_step,
    create_computer_task,
    get_computer_task,
    is_action_allowed,
    is_direct_mode_active,
    normalize_action,
    redact_computer_action,
    set_task_status,
    task_scope,
)
from conveyor.desktop.human_takeover import HumanTakeoverStore
from conveyor.desktop.desktop_computer_backends import (
    ComputerBackendError,
    HttpComputerBackend,
    FakeComputerBackend,
    build_backend,
)
from conveyor.desktop.desktop_computer_progress import (
    _MUTATING_ACTIONS,
    _with_observed_target,
    _mutation_identity,
    _focus_identity,
    _reported_window_title,
    _windows_have_title,
    _fresh_browser_page_state,
    _VisualProgress,
    _browser_kind,
    _observed_browser_kind,
    _browser_foreground_observed,
)
from conveyor.desktop.desktop_computer_gates import (
    _NAV_PAINT_SECONDS,
    _NAV_SAMPLE_SECONDS,
    _NAV_TIMEOUT_SECONDS,
    _is_browser_navigation,
    _BrowserSubmission,
    _NavigationSettle,
    _failure_signature,
    _reject_done,
    _latest_mutation_failed,
    _action_text,
)


async def run_computer_loop(
    settings: Settings,
    goal: str,
    *,
    planner: Any,
    backend: Any,
    operator_id: str = "",
    chat_id: str = "",
    channel: str = "",
    max_steps: int,
    max_seconds: int,
    direct_mode: bool,
    stop_check: Callable[[], bool] | None = None,
    task_id: str | None = None,
    open_with_observe: bool = False,
) -> dict:
    """Run the action loop. Returns a summary dict.

    Pre-conditions (caller's job): CONVEYOR_COMPUTER_USE_ENABLED and
    direct mode must already be satisfied. This function focuses on the
    loop + safety enforcement, and re-checks both each iteration.
    """
    if task_id is None:
        created = create_computer_task(
            settings,
            goal,
            direct_mode=direct_mode,
            max_steps=max_steps,
            max_seconds=max_seconds,
            operator_id=operator_id,
            chat_id=chat_id,
            channel=channel,
        )
        if not created.get("ok"):
            return {"ok": False, "error": created.get("error"), "message": created.get("message")}
        task_id = created["task_id"]
    else:
        existing = get_computer_task(settings, task_id)
        if not isinstance(existing, dict):
            return {"ok": False, "error": "task_not_running", "task_id": task_id}
        if existing.get("status") != "running":
            # A background executor can start after /computer_stop has
            # already finalized the pre-created task. Preserve that terminal
            # state so operator_stop is not reported as task_not_running.
            return {
                "ok": True,
                "task_id": task_id,
                "status": existing.get("status"),
                "summary": existing.get("summary"),
                "blocked_reason": existing.get("blocked_reason"),
                "steps_used": existing.get("step_seq", 0),
                "trajectory_len": len(existing.get("trajectory", []) or []),
            }
    start = time.monotonic()
    pause_started: float | None = None
    steps_used = 0
    false_done = 0
    observation: dict[str, Any] = {"initial": True}
    trajectory: list[dict] = []
    followup_observe = False
    fallback_observe = False
    target_app_suppressed = False
    last_failed_signature: tuple | None = None
    repeated_failures = 0
    progress = _VisualProgress()
    nav: _NavigationSettle | None = None
    nav_unsettled = False
    submission = _BrowserSubmission(goal)
    browser_goal = goal_needs_browser(goal) and not is_observe_only_goal(goal)
    takeover_store = HumanTakeoverStore(settings)
    # The lease that pauses this task is the one for the desktop it acts on.
    scope = task_scope(get_computer_task(settings, task_id))

    while steps_used < max_steps:
        # Operator stop or external cancel remains authoritative even
        # while a human owns the GUI.
        if stop_check is not None and stop_check():
            set_task_status(settings, task_id, "stopped", blocked_reason="operator_stop")
            break
        task = get_computer_task(settings, task_id)
        if not isinstance(task, dict) or task.get("status") != "running":
            # Cancelled by /computer_stop.
            break

        # Direct mode is opt-in and TTL-bounded. The operator disarming it
        # (or the arm expiring) must stop an already-running task: hands
        # free is no longer permitted.
        if direct_mode and not is_direct_mode_active(settings):
            set_task_status(settings, task_id, "stopped", blocked_reason="direct mode disarmed or expired")
            break

        # Human takeover is an exclusive GUI lease. Do not even observe
        # the desktop while a human may be typing secrets/payment data.
        # The store has its own TTL, so a lost browser session cannot
        # pause automation forever.
        takeover = takeover_store.current(scope)
        if takeover is not None:
            if pause_started is None:
                pause_started = time.monotonic()
            await asyncio.sleep(0.25)
            continue
        # Anything planned from here on was planned against this screen.
        iteration_started = time.time()
        if pause_started is not None:
            start += time.monotonic() - pause_started
            pause_started = None
            # Discard any planner result and refresh the desktop after a
            # handoff. The old plan was made against a pre-human screen.
            followup_observe = True
            progress.reset()
            # The human may have changed the page. Drop the in-flight
            # navigation samples and look at the desktop again.
            nav = None
            nav_unsettled = False
            submission = _BrowserSubmission(goal)
            # The human may have changed the desktop. Consecutive
            # pre-takeover failures are not evidence about the new screen.
            repeated_failures = 0
            last_failed_signature = None

        if nav is not None and nav.active:
            now = _monotonic()
            if time.monotonic() - start > max_seconds:
                set_task_status(settings, task_id, "stopped", blocked_reason="max_seconds reached")
                break
            if now >= nav.deadline:
                nav.active = False
                nav_unsettled = not nav.loaded_after_deadline(now)
                if not nav_unsettled:
                    progress.note_observe(observation)
                goto_execute = False
            elif now < nav.next_sample_at:
                await _sleep(min(0.25, nav.next_sample_at - now))
                continue
            else:
                action = {"action": "observe"}
                # No planner call and no extra key while the submission paints.
                goto_execute = True
        else:
            goto_execute = False

        thought: str | None = None
        if goto_execute:
            pass
        elif followup_observe or fallback_observe or progress.recover_next:
            # A failed targeted observation must be followed by a plain
            # screenshot: never re-inject the same broken target_app.
            # One verified browser refocus is a different recovery from
            # repeating the click that did not change the screen.
            action = {"action": "observe"}
            if progress.recover_next and browser_goal and not fallback_observe:
                action["ensure_browser"] = True
            followup_observe = False
            fallback_observe = False
        else:
            # Explicit read-only goals use a deterministic observe->done
            # policy so the planner cannot add an unnecessary click.
            action = maybe_observe_only_action(goal=goal, trajectory=trajectory)
            if action is None:
                # Simple single-digit goals bypass Codex to avoid multi-click
                # thrash (e.g. display ending as 113 instead of 1).
                action = maybe_simple_digit_action(
                    goal=goal,
                    observation=observation,
                    trajectory=trajectory,
                )
            if action is None:
                # "再点等号" presses that button. A missing label falls
                # through so Codex can use the screenshot.
                action = maybe_followup_label_action(
                    goal=goal,
                    observation=observation,
                    trajectory=trajectory,
                )
            if (
                action is None
                and open_with_observe
                and not trajectory
                and not observation.get("screenshot_id")
            ):
                # The model cannot see the screen until a screenshot
                # exists. Looking first saves one Codex round trip.
                action = {"action": "observe"}
                if browser_goal:
                    # An OS-controlled browser preflight (Linux only);
                    # independent X11 desktops have their own bootstrap.
                    action["ensure_browser"] = True
            if action is None:
                try:
                    remaining = max_seconds - (time.monotonic() - start)
                    if remaining <= 0:
                        set_task_status(settings, task_id, "stopped", blocked_reason="max_seconds reached")
                        break
                    planner_timeout = min(float(settings.codex_timeout_seconds), remaining)
                    action = await asyncio.wait_for(
                        planner.next_action(
                            goal=goal,
                            observation=dict(observation, browser_navigation_status=submission.status(observation)),
                            trajectory=trajectory,
                            steps_used=steps_used,
                            max_steps=max_steps,
                        ),
                        timeout=max(0.1, planner_timeout),
                    )
                except asyncio.TimeoutError:
                    set_task_status(settings, task_id, "stopped", blocked_reason="planner_timeout")
                    break
                except Exception as exc:  # pragma: no cover - defensive
                    set_task_status(
                        settings,
                        task_id,
                        "error",
                        blocked_reason=f"planner_error:{type(exc).__name__}",
                    )
                    break
            # The planner's reasoning is kept for the trajectory only.
            # It is removed here so no backend ever sees it.
            thought = pop_thought(action)
            target_app = infer_target_app(goal)
            if (
                target_app and not target_app_suppressed
                and action.get("action") == "observe" and not action.get("target_app")
            ):
                action["target_app"] = target_app
        action = normalize_action(action)
        if action.get("ensure_browser") is not True or not browser_goal or is_observe_only_goal(goal):
            action.pop("ensure_browser", None)
        action = _with_observed_target(action, observation)
        act = action.get("action")

        if (
            browser_goal and act in {"type", "hotkey", "scroll"}
            and not _browser_foreground_observed(observation)
        ):
            # A blind plan, or an observation of a launcher, is not a
            # keyboard target. Resolve the browser before asking again.
            action = {"action": "observe", "ensure_browser": True}
            target = infer_target_app(goal)
            if target:
                action["target_app"] = target
            act = "observe"

        if act == "done":
            # A planner claim is not evidence that Firefox is on screen.
            # The browser gate checks a fresh observation and, when the
            # desktop supplied a title, a blank or error page. It does
            # not read the screenshot.
            reason = _reject_done(
                goal=goal,
                browser_goal=browser_goal,
                observation=observation,
                trajectory=trajectory,
                progress=progress,
                navigation_pending=bool(nav is not None and nav.active) or nav_unsettled,
                address_pending=submission.pending,
            )
            if reason == "no_visual_progress":
                set_task_status(settings, task_id, "stopped", blocked_reason=reason)
                break
            if reason:
                false_done += 1
                trajectory.append({
                    "action_type": "done",
                    "result_ok": False,
                    "error": reason,
                })
                if false_done >= 2:
                    set_task_status(
                        settings,
                        task_id,
                        "error",
                        blocked_reason=reason,
                    )
                    break
                if reason == "navigation_unsettled" and nav_unsettled:
                    # One bounded fresh sampling period lets a slow page
                    # recover; it never declares an unstable frame done.
                    nav = _NavigationSettle(_monotonic())
                    nav_unsettled = False
                # Look again before the next done. A second claim has to
                # see the same invalid page, not a screenshot-less fallback.
                if (
                    reason == "unverified_browser_window"
                    and _browser_foreground_observed(observation)
                ):
                    followup_observe = True
                continue
            set_task_status(settings, task_id, "done", summary=action.get("summary") or "completed")
            break
        if act == "stop":
            set_task_status(settings, task_id, "stopped", blocked_reason=action.get("reason") or "planner_stop")
            break

        # Allow-list + blocked-keyword guard on the action itself.
        if not is_action_allowed(settings, action):
            set_task_status(settings, task_id, "blocked", blocked_reason=f"disallowed_action:{act}")
            break
        hit = contains_blocked_keyword(settings, _action_text(action))
        if hit is not None:
            set_task_status(settings, task_id, "blocked", blocked_reason=f"blocked_keyword:{hit}")
            break

        # Re-check the exclusive lease immediately before creating a
        # mutating/observe step, closing the planner-to-executor race.
        if takeover_store.current(scope) is not None:
            if pause_started is None:
                pause_started = time.monotonic()
            continue
        # A takeover that opened *and closed* while the planner was thinking
        # is invisible to the check above, but the human may have changed
        # the screen: drop this action and go through the post-takeover reset.
        latest_takeover = takeover_store.latest_started_at(scope)
        if latest_takeover is not None and latest_takeover >= iteration_started:
            pause_started = time.monotonic()
            continue

        # Create + execute the step.
        step = create_computer_step(settings, task_id, action)
        if not step.get("ok"):
            if step.get("error") == "human_takeover_active":
                if pause_started is None:
                    pause_started = time.monotonic()
                followup_observe = True
                continue
            set_task_status(settings, task_id, "error", blocked_reason=step.get("error", "step_create_failed"))
            break
        step_id = step["step_id"]
        # Compare the actual post-action screenshot, not just the tool's
        # success return code. PNG hashes are retained only as metadata.
        before_visual_hash = observation.get("sha256") if isinstance(observation, dict) else None
        recovering = progress.recover_next and act == "observe"
        step_start = time.monotonic()
        try:
            result = await backend.execute_step(settings, task_id, step_id, action)
        except ComputerBackendError as exc:
            # /computer_stop can cancel the task while the Mac is
            # completing the current step. Preserve operator_stop rather
            # than overwriting the deliberate stopped state with error.
            current_task = get_computer_task(settings, task_id)
            if isinstance(current_task, dict) and current_task.get("status") == "stopped":
                break
            if str(exc) == "human_takeover_active":
                # The pending step was never claimed/executed. Re-enter
                # the lease wait and, after release, observe before using
                # the planner again.
                followup_observe = True
                continue
            if str(exc) in {"task_not_running", "step_cancelled"}:
                set_task_status(settings, task_id, "stopped", blocked_reason="operator_stop")
                break
            set_task_status(settings, task_id, "error", blocked_reason=str(exc))
            break
        duration_ms = int((time.monotonic() - step_start) * 1000)
        success = bool(result.get("result_ok", True)) if isinstance(result, dict) else False
        error_code = str((result or {}).get("error") or "") if isinstance(result, dict) else "invalid_result"
        settle_outcome = None
        if (
            nav is not None and (nav.active or nav_unsettled) and act == "observe" and success
            and isinstance(result, dict)
        ):
            settle_outcome = nav.sample(result, _monotonic())
            if settle_outcome == "settled":
                nav_unsettled = False
        # Samples taken while a navigation is still painting are not stalls.
        # A loading title is not a stable sample and is not a stall either.
        if act == "observe" and success and isinstance(result, dict) and settle_outcome not in {"sampling", "loading"}:
            if recovering:
                if progress.note_recovery_observe(result):
                    result["effect"] = "no_visible_change"
                else:
                    result["effect"] = "visible_change"
            else:
                effect = progress.note_observe(result)
                if effect == "progress":
                    result["effect"] = "visible_change"
                elif effect in {"unchanged", "needs_recovery", "stall"}:
                    result["effect"] = "no_visible_change"
        elif act in _MUTATING_ACTIONS and success:
            submission.note_success(action, observation)
            progress.note_mutation(action, before_visual_hash, observation)
            if _is_browser_navigation(action, observation):
                nav = _NavigationSettle(_monotonic())
                nav_unsettled = False
        # A successful step does not clear repeated_failures. An observe
        # inserted between two failed attempts is not a new plan, and a
        # later success of a different action is not proof the failing
        # attempt started working.

        if not success:
            signature = _failure_signature(action, error_code)
            repeated_failures = repeated_failures + 1 if signature == last_failed_signature else 1
            last_failed_signature = signature
            if (
                error_code in {"target_app_not_found", "target_app_activate_failed", "target_app_not_running"}
                or error_code.startswith("browser_") or error_code == "xdotool_missing"
            ):
                target_app_suppressed = True
                fallback_observe = True
        # Record a redacted trajectory entry (include short clicked_label for completion).
        clicked_label = resolve_clicked_label(action, observation)
        entry = {
            "action_type": act,
            "action_redacted": redact_computer_action(action),
            "result_ok": bool(result.get("result_ok", True)) if isinstance(result, dict) else True,
            "screenshot_id": (result or {}).get("screenshot_id"),
            "screenshot_hash": (result or {}).get("sha256"),
            "error": (result or {}).get("error"),
            "duration_ms": duration_ms,
        }
        if isinstance(result, dict) and result.get("effect"):
            entry["effect"] = result["effect"]
        # Preserve only the already allow-listed, short driver metadata
        # that makes a desktop click auditable without storing UI text.
        if isinstance(result, dict):
            for field in ("active_app", "click_method", "pid", "window_id", "ax_app"):
                value = result.get(field)
                if value is not None:
                    entry[field] = value
        if clicked_label:
            entry["clicked_label"] = clicked_label
        if thought:
            entry["thought"] = thought
        append_trajectory(settings, task_id, entry)
        trajectory.append(entry)
        if isinstance(result, dict):
            # Preserve AX hints across non-observe steps so simple-digit
            # completion still sees labels after a click result.
            merged = dict(result)
            for k in ("pid", "window_id", "element_hints", "ax_app"):
                if merged.get(k) is None and observation.get(k) is not None:
                    merged[k] = observation.get(k)
            merged.pop("window_title", None)
            if result.get("screenshot_id"):
                # Bind this screenshot only. A previous loaded state does
                # not carry onto a later capture that has no state of its own.
                merged["browser_page_state"] = _fresh_browser_page_state(result)
            else:
                merged.pop("browser_page_state", None)
            observation = merged
        steps_used += 1
        if act != "observe":
            followup_observe = True
        if nav is not None and nav.active:
            followup_observe = False
        if repeated_failures >= 3:
            set_task_status(settings, task_id, "error", blocked_reason="repeated_action_failure")
            break
        if act == "observe" and success and isinstance(result, dict) and settle_outcome not in {"sampling", "loading"}:
            if (recovering and result.get("effect") == "no_visible_change") or (
                progress.same_unchanged >= 2 and progress.recovery_used and not progress.recover_next
            ):
                set_task_status(settings, task_id, "stopped", blocked_reason="no_visual_progress")
                break

        # Post-step app gate: blocklist always; allowlist only for
        # mutating actions. Bare observe often reports frontmost=Codex
        # while the goal app is Calculator — must not stop the task.
        active_app = (result or {}).get("active_app")
        if active_app:
            from conveyor.desktop.desktop_computer_requests import (
                action_enforces_app_allowlist,
                check_app_allowlist_blocklist,
            )
            is_ok, reason = check_app_allowlist_blocklist(
                settings,
                active_app,
                enforce_allowlist=action_enforces_app_allowlist(action),
            )
            if not is_ok:
                set_task_status(settings, task_id, "stopped", blocked_reason=reason)
                break

        # Hard caps. Running out of steps is a stop, same as running
        # out of time. A "done" row would look like the goal was met.
        if steps_used >= max_steps:
            set_task_status(
                settings,
                task_id,
                "stopped",
                blocked_reason="max_steps reached",
            )
            break
        if time.monotonic() - start > max_seconds:
            set_task_status(settings, task_id, "stopped", blocked_reason="max_seconds reached")
            break

    final = get_computer_task(settings, task_id) or {}
    screenshot_id = ""
    for step in reversed(trajectory):
        if isinstance(step, dict) and isinstance(step.get("screenshot_id"), str):
            screenshot_id = step["screenshot_id"]
            break
    return {
        "ok": True,
        "task_id": task_id,
        "status": final.get("status"),
        "summary": final.get("summary"),
        "blocked_reason": final.get("blocked_reason"),
        "steps_used": steps_used,
        "trajectory_len": len(trajectory),
        "screenshot_id": screenshot_id,
    }


def _monotonic() -> float:
    """Loop clock. Tests replace this without touching asyncio's clock."""
    return time.monotonic()


async def _sleep(seconds: float) -> None:
    """Loop wait. Tests replace this without replacing asyncio.sleep."""
    await asyncio.sleep(seconds)
