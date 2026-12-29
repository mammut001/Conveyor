"""handlers/tools/computer_tools.py — Computer Use executors."""
from __future__ import annotations

import json

from conveyor.core.config import Settings
from handlers.ops import _safe_truncate

def _format_loop_result(settings: Settings, result: dict) -> str:
    if not result.get("ok"):
        return f"❌ {result.get('error')}: {result.get('message')}"
    status = result.get("status")
    summary = result.get("summary")
    task_id = result.get("task_id")
    
    is_failure = (status != "done") or (summary == "max_steps reached")
    if is_failure:
        from conveyor.desktop.desktop_computer_requests import get_computer_task
        task = get_computer_task(settings, task_id) or {}
        trajectory = task.get("trajectory", []) or []
        
        reason = result.get("blocked_reason") or summary or status
        
        last_action_str = "None"
        if trajectory:
            last = trajectory[-1]
            action_type = last.get("action_type")
            redacted = last.get("action_redacted") or {}
            args = {k: v for k, v in redacted.items() if k != "action"}
            args_str = json.dumps(args, ensure_ascii=False) if args else ""
            last_action_str = f"{action_type} {args_str}".strip()
            
        last_screenshot_id = "None"
        last_screenshot_hash = "None"
        for step in reversed(trajectory):
            if step.get("screenshot_id"):
                last_screenshot_id = step.get("screenshot_id")
                last_screenshot_hash = step.get("screenshot_hash") or "None"
                break
                
        lines = [
            f"❌ Task failed/stopped",
            f"Task ID: {task_id}",
            f"Stop Reason: {reason}",
            f"Last Action: {last_action_str}",
            f"Last Screenshot: {last_screenshot_id} (hash: {last_screenshot_hash})",
            f"Steps Completed: {result.get('steps_used', 0)}",
            f"Suggestion: Run `/computer_log {task_id}` to view details.",
        ]
        return _safe_truncate("\n".join(lines))
        
    lines = [f"🖥 Computer Use 任务 {task_id}", ""]
    lines.append(f"状态: {status}")
    lines.append(f"步数: {result.get('steps_used')}")
    if summary:
        lines.append(f"摘要: {summary}")
    if result.get("blocked_reason"):
        lines.append(f"停止原因: {result.get('blocked_reason')}")
    from conveyor.desktop.desktop_computer_requests import safe_screenshot_id

    shot = safe_screenshot_id(result.get("screenshot_id"))
    if shot:
        lines.append(f"截图: {shot}")
    return _safe_truncate("\n".join(lines))


def _computer_app_capability(settings: Settings, app: str) -> str:
    from conveyor.desktop.desktop_computer_requests import check_app_allowlist_blocklist

    name = (app or "").strip()
    if not name:
        return ""
    allowed, reason = check_app_allowlist_blocklist(
        settings, name, enforce_allowlist=True,
    )
    if not allowed:
        return f"App capability: refused ({reason})"
    lower = name.lower()
    if lower in {"calculator", "finder", "notes", "textedit", "calendar", "mail", "preview"}:
        return "App capability: AX reliable (recommended for dogfood)"
    if lower in {"safari", "chrome", "google chrome", "firefox", "microsoft edge", "edge"}:
        return "App capability: usually usable; complex pages/WebViews may need coordinate fallback"
    if any(token in lower for token in ("remote", "rdp", "game", "canvas", "simulator")):
        return "App capability: best effort; screenshot/coordinate fallback likely"
    return "App capability: variable; run observe first and prefer AX element hints"


async def exec_computer_status(settings: Settings, _arg: str) -> str:
    """P5.6 Computer Use status: enabled flag, direct-mode source, Cua probe."""
    from conveyor.desktop.desktop_computer_requests import (
        arm_remaining_seconds,
        direct_mode_source,
        get_active_task,
        is_direct_mode_active,
        _parse_iso,
        _utc_now,
    )
    from conveyor.desktop.desktop_cua import probe_cua_driver
    from nodes.state import get_desktop_runtime, is_desktop_online
    import time

    enabled = settings.conveyor_computer_use_enabled
    direct_enabled = settings.conveyor_computer_direct_enabled
    source = direct_mode_source(settings) if (enabled and direct_enabled) else None
    lines = ["🖥 Computer Use (P5.6 Direct)", ""]
    lines.append(f"启用: {'是' if enabled else '否 (CONVEYOR_COMPUTER_USE_ENABLED=false)'}")
    lines.append(
        f"Direct 开关: {'是' if direct_enabled else '否 (CONVEYOR_COMPUTER_DIRECT_ENABLED=false)'}"
    )

    # Direct mode state (requires USE + DIRECT; arm or always_direct)
    direct_active = is_direct_mode_active(settings)
    lines.append(f"Direct 模式: {'启用' if direct_active else '未启用'}")
    if source:
        lines.append(f"Direct 模式来源: {source}")
        if source == "armed":
            lines.append(f"剩余 TTL: {arm_remaining_seconds(settings)}s")
    lines.append(f"Always-Direct: {'是' if settings.conveyor_computer_always_direct else '否'}")
    lines.append(
        f"Max steps: {settings.conveyor_computer_max_steps}, "
        f"Max seconds: {settings.conveyor_computer_max_seconds}"
    )
    
    # Cua driver probe
    lines.append(f"Cua driver command: {settings.conveyor_cua_driver_cmd}")
    if enabled:
        probe = probe_cua_driver(settings.conveyor_cua_driver_cmd, settings=settings)
        if probe.get("available"):
            lines.append(f"Cua driver: 可用 ({probe.get('path')})")
            if probe.get("version"):
                lines.append(f"Cua driver version: {probe.get('version')}")
            perms = probe.get("permissions")
            if isinstance(perms, dict):
                status = perms.get("status") or "unknown"
                accessibility = perms.get("accessibility")
                screen_rec = perms.get("screen_recording")
                daemon = perms.get("daemon_running")
                daemon_text = "yes" if daemon is True else "no" if daemon is False else "unknown"
                lines.append(f"Cua permissions: {status} (daemon: {daemon_text})")
                lines.append(f"Accessibility: {accessibility}, Screen Recording: {screen_rec}")
                reason = perms.get("reason")
                if status != "granted" and isinstance(reason, str) and reason.strip():
                    lines.append(f"Cua permissions note: {reason[:320]}")
        else:
            lines.append(f"Cua driver: 未找到 ({probe.get('error')}) — 仅 Mac 端需要")

    # App allowlist / blocklist
    allowed_apps = getattr(settings, "conveyor_computer_allowed_apps", ())
    blocked_apps = getattr(settings, "conveyor_computer_blocked_apps", ())
    lines.append(f"Allowed apps: {', '.join(allowed_apps) if allowed_apps else '无限制'}")
    lines.append(f"Blocked apps: {', '.join(blocked_apps) if blocked_apps else '无'}")
    requested_app = (_arg or "").strip()
    if requested_app:
        lines.append(f"Target app: {requested_app[:128]}")
        lines.append(_computer_app_capability(settings, requested_app))
    else:
        lines.append("Capability: native AX reliable; browsers usually usable; canvas/remote desktop best effort")

    # Node heartbeat state
    node_id = settings.conveyor_desktop_node_id or "macbook-payton"
    node_state = get_desktop_runtime(settings, node_id)
    online = is_desktop_online(settings, node_id)
    if node_state:
        poll_comp = node_state.get("poll_computer", False)
        last_seen = node_state.get("last_seen_at")
        elapsed = int(time.time() - last_seen) if last_seen else -1
        lines.append(f"Desktop agent poll-computer: {'enabled' if poll_comp else 'disabled'}")
        if elapsed >= 0:
            lines.append(f"Desktop last heartbeat: {elapsed}s ago (online: {online})")
        else:
            lines.append("Desktop last heartbeat: Never")
    else:
        lines.append("Desktop agent heartbeat: No heartbeat received yet")

    # Active task status
    active = get_active_task(settings)
    lines.append("")
    if active:
        task_id = active.get("task_id")
        created_at_dt = _parse_iso(active.get("created_at"))
        elapsed_sec = int((_utc_now() - created_at_dt).total_seconds()) if created_at_dt else 0
        
        trajectory = active.get("trajectory", []) or []
        last_action_str = "None"
        if trajectory:
            last = trajectory[-1]
            last_action_str = last.get("action_type")
            
        lines.append(f"运行中任务: {task_id}")
        lines.append(f"目标: {active.get('goal')}")
        lines.append(f"Attempt: {active.get('attempt', 1)}")
        if active.get("retry_of"):
            lines.append(f"重试来源: {active.get('retry_of')}")
        lines.append(f"已执行步数: {active.get('step_seq', 0)}")
        lines.append(f"已运行时间: {elapsed_sec}s")
        lines.append(f"最后动作: {last_action_str}")
    else:
        lines.append("运行中任务: 无")
        
    return _safe_truncate("\n".join(lines))


async def exec_computer_observe(settings: Settings, arg: str) -> str:
    """Trigger one desktop observation (screenshot/state metadata)."""
    from conveyor.desktop.desktop_computer_requests import (
        contains_blocked_keyword,
        is_direct_mode_active,
    )
    from conveyor.desktop.desktop_computer_planner import ScriptedPlanner
    from conveyor.desktop.desktop_computer_loop import build_backend, run_computer_loop

    if not settings.conveyor_computer_use_enabled:
        return "⚠️ Computer Use 未启用 (CONVEYOR_COMPUTER_USE_ENABLED=false)。"
    if contains_blocked_keyword(settings, arg or ""):
        return "⛔ 含受限关键词，已拒绝。"
    if not is_direct_mode_active(settings):
        return "⚠️ Direct 模式未启用。先 /computer_arm [分钟] 或设置 CONVEYOR_COMPUTER_ALWAYS_DIRECT=true。"
    planner = ScriptedPlanner([{"action": "observe"}, {"action": "done", "summary": "observed"}])
    backend = build_backend(settings)
    result = await run_computer_loop(
        settings, "observe desktop", planner=planner, backend=backend,
        max_steps=2, max_seconds=30, direct_mode=True,
    )
    if not result.get("ok"):
        return _format_loop_result(settings, result)
    # Surface the last observation metadata from the trajectory.
    from conveyor.desktop.desktop_computer_requests import get_computer_task
    task = get_computer_task(settings, result["task_id"]) or {}
    last = None
    for entry in task.get("trajectory", []):
        if isinstance(entry, dict) and entry.get("screenshot_id"):
            last = entry
    if last:
        return _safe_truncate(
            f"🖥 桌面观察完成\n\n"
            f"screenshot_id: {last.get('screenshot_id')}\n"
            f"动作步数: {result.get('steps_used')}"
        )
    return _format_loop_result(settings, result)


async def exec_computer_action(settings: Settings, arg: str) -> str:
    """Execute a single desktop action from a JSON action payload."""
    from conveyor.desktop.desktop_computer_requests import (
        append_trajectory,
        contains_blocked_keyword,
        create_computer_step,
        create_computer_task,
        is_action_allowed,
        is_direct_mode_active,
        normalize_action,
        redact_computer_action,
        set_task_status,
    )
    from conveyor.desktop.desktop_computer_loop import build_backend

    if not settings.conveyor_computer_use_enabled:
        return "⚠️ Computer Use 未启用 (CONVEYOR_COMPUTER_USE_ENABLED=false)。"
    if not is_direct_mode_active(settings):
        return "⚠️ Direct 模式未启用。先 /computer_arm [分钟] 或设置 CONVEYOR_COMPUTER_ALWAYS_DIRECT=true。"
    try:
        action = json.loads(arg)
    except Exception:
        return '参数需为 JSON action，例如: {"action":"click","x":100,"y":100}'
    if not isinstance(action, dict) or "action" not in action:
        return "缺少 action 字段。"
    if not is_action_allowed(settings, action):
        return f"不允许的动作: {action.get('action')}"
    # ensure_ascii=False: escaped as \uXXXX, no Chinese keyword could ever match.
    if contains_blocked_keyword(settings, json.dumps(action, ensure_ascii=False)):
        return "⛔ 含受限关键词，已拒绝。"

    backend = build_backend(settings)
    node_id = settings.conveyor_desktop_node_id or "macbook-payton"
    created = create_computer_task(
        settings, "single action", direct_mode=True,
        max_steps=1, max_seconds=30, operator_id="", chat_id="", channel="",
    )
    if not created.get("ok"):
        return _format_loop_result(settings, created)
    task_id = created["task_id"]
    step = create_computer_step(settings, task_id, action)
    if not step.get("ok"):
        # The task row already exists. A refused step must not stay the active task.
        reason = str(step.get("error") or "step_create_failed")
        set_task_status(
            settings,
            task_id,
            "stopped" if reason == "human_takeover_active" else "error",
            blocked_reason=reason,
        )
        if reason == "human_takeover_active":
            return "⚠️ 人工接管期间，有人正在控制桌面。"
        return f"动作执行失败: {reason}"
    step_id = step["step_id"]
    try:
        result = await backend.execute_step(settings, task_id, step_id, normalize_action(action))
        result_dict = result if isinstance(result, dict) else {}
        result_ok = bool(result_dict.get("result_ok", True))
        error_text = str(result_dict.get("error") or "")
        entry = {
            "action_type": action.get("action"),
            "action_redacted": redact_computer_action(action),
            "result_ok": result_ok,
            "screenshot_id": result_dict.get("screenshot_id"),
        }
        if not result_ok:
            entry["error"] = error_text or "step_failed"
        append_trajectory(settings, task_id, entry)
        if not result_ok:
            set_task_status(
                settings, task_id, "error",
                blocked_reason=error_text or "step_failed",
            )
            return _safe_truncate(
                f"❌ 动作执行失败: {action.get('action')}\n错误: {error_text or 'step_failed'}"
            )
        set_task_status(settings, task_id, "done", summary="single action executed")
        res_str = json.dumps(result, ensure_ascii=False) if isinstance(result, dict) else str(result)
        return _safe_truncate(f"✅ 动作已执行: {action.get('action')}\n结果: {res_str}")
    except Exception as exc:
        reason = str(exc)
        set_task_status(settings, task_id, "error", blocked_reason=reason)
        if reason == "human_takeover_active":
            return "⚠️ 人工接管期间，有人正在控制桌面。"
        return f"动作执行失败: {type(exc).__name__}"


def _computer_task_preflight(settings: Settings, arg: str) -> tuple[str | None, str | None]:
    """Validate a task before it is placed in the persistent task store."""
    from conveyor.desktop.desktop_computer_requests import contains_blocked_keyword, is_direct_mode_active

    if not settings.conveyor_computer_use_enabled:
        return None, "⚠️ Computer Use 未启用 (CONVEYOR_COMPUTER_USE_ENABLED=false)。"
    goal = (arg or "").strip()
    if not goal:
        return None, "用法: /computer_task <目标>\n例如: /computer_task 打开 Chrome 并访问 conveyor.dev"
    if contains_blocked_keyword(settings, goal):
        return None, "⛔ 目标含受限关键词，已拒绝执行任何桌面动作。"
    if not is_direct_mode_active(settings):
        return None, (
            "⚠️ Direct 模式未启用，无法自动执行。\n"
            "先 /computer_arm [分钟] 启用(或设置 CONVEYOR_COMPUTER_ALWAYS_DIRECT=true)。"
        )
    return goal, None


def prepare_computer_task(
    settings: Settings,
    arg: str,
    *,
    operator_id: str = "",
    chat_id: str = "",
    channel: str = "",
    idempotency_key: str = "",
) -> dict:
    """Create a running task record before sending the chat acknowledgement."""
    from conveyor.desktop.desktop_computer_requests import create_computer_task

    goal, error = _computer_task_preflight(settings, arg)
    if error:
        return {"ok": False, "message": error}
    created = create_computer_task(
        settings,
        goal or "",
        direct_mode=True,
        max_steps=settings.conveyor_computer_max_steps,
        max_seconds=settings.conveyor_computer_max_seconds,
        operator_id=operator_id,
        chat_id=chat_id,
        channel=channel,
        idempotency_key=idempotency_key,
        single_active=True,
    )
    return created


def prepare_computer_retry(
    settings: Settings,
    task_id: str = "",
    *,
    operator_id: str = "",
    chat_id: str = "",
    channel: str = "",
    idempotency_key: str = "",
) -> dict:
    """Prepare a fresh linked attempt; never replay prior actions."""
    from conveyor.desktop.desktop_computer_requests import (
        get_computer_task,
        list_recent_computer_tasks,
        retry_computer_task,
    )

    task_id = (task_id or "").strip()
    if not task_id:
        for task in list_recent_computer_tasks(settings, limit=20):
            if task.get("status") in {"stopped", "blocked", "error"}:
                task_id = str(task.get("task_id") or "")
                break
    if not task_id:
        return {"ok": False, "message": "没有可重试的 Computer Use 任务。"}
    previous = get_computer_task(settings, task_id)
    if not previous:
        return {"ok": False, "message": f"未找到任务 {task_id}。"}
    goal, error = _computer_task_preflight(settings, str(previous.get("goal") or ""))
    if error:
        return {"ok": False, "message": error}
    result = retry_computer_task(
        settings,
        task_id,
        idempotency_key=idempotency_key,
        operator_id=operator_id,
        chat_id=chat_id,
        channel=channel,
    )
    if result.get("ok"):
        result["goal"] = goal
    return result


async def exec_computer_task_for_chat(
    settings: Settings, arg: str, *, operator_id: str, chat_id: str, channel: str,
) -> str:
    """Run a desktop task on behalf of one conversation."""
    prepared = prepare_computer_task(settings, arg, operator_id=operator_id, chat_id=chat_id, channel=channel)
    if not prepared.get("ok"):
        return str(prepared.get("message") or prepared.get("error") or "任务创建失败")
    return await exec_computer_task(settings, arg, task_id=str(prepared.get("task_id") or ""))


async def exec_computer_task(settings: Settings, arg: str, *, task_id: str | None = None) -> str:
    """Run the Codex action loop to complete a desktop goal (hands-free)."""
    from conveyor.desktop.desktop_computer_planner import CodexPlanner
    from conveyor.desktop.desktop_computer_loop import build_backend, run_computer_loop
    from conveyor.desktop.desktop_computer_requests import load_computer_session, set_task_status
    from handlers.intent import is_desktop_followup

    goal, error = _computer_task_preflight(settings, arg)
    if error:
        # The chat handler may have created a running task before this
        # background execution starts. Never leave that record active when
        # a late config/TTL preflight rejects it.
        if task_id:
            set_task_status(settings, task_id, "stopped", blocked_reason="preflight_failed")
        return error
    if task_id is None:
        prepared = prepare_computer_task(settings, goal or "")
        if not prepared.get("ok"):
            return str(prepared.get("message") or prepared.get("error") or "任务创建失败")
        task_id = prepared.get("task_id")
    from conveyor.desktop.desktop_computer_loop import ComputerBackendError
    from conveyor.desktop.desktop_x11 import X11ComputerBackend
    try:
        backend = build_backend(settings, task_id)
    except ComputerBackendError as exc:
        set_task_status(settings, task_id, "error", blocked_reason=str(exc))
        return "⚠️ 这个 Agent 的桌面还没有就绪，请稍后再试。"
    # An agent's own desktop is a different screen with different rules; the
    # remembered planner thread belongs to the host desktop.
    own_desktop = isinstance(backend, X11ComputerBackend)
    previous = load_computer_session(settings) if (is_desktop_followup(goal or "") and not own_desktop) else None
    resume_id = str(previous.get("thread_id") or "") if previous else None
    planner = CodexPlanner(settings, resume_thread_id=resume_id or None, screen_coordinates=own_desktop)
    result = await run_computer_loop(
        settings, goal, planner=planner, backend=backend,
        max_steps=settings.conveyor_computer_max_steps,
        max_seconds=settings.conveyor_computer_max_seconds,
        direct_mode=True,
        task_id=task_id,
        open_with_observe=True,
    )
    if not own_desktop:
        _remember_desktop_session(settings, planner, goal or "", result, previous)
    return _format_loop_result(settings, result)


def _remember_desktop_session(
    settings: Settings,
    planner: object,
    goal: str,
    result: dict,
    previous: dict | None,
) -> None:
    """Keep the Codex thread for the next short click. A blocked task drops it."""
    from conveyor.desktop.desktop_computer_requests import clear_computer_session, save_computer_session
    from handlers.intent import is_desktop_followup

    status = str(result.get("status") or "")
    if status == "blocked":
        clear_computer_session(settings)
        return
    thread_id = getattr(planner, "thread_id", None)
    if not thread_id and previous and is_desktop_followup(goal):
        thread_id = previous.get("thread_id")
    if not thread_id or status not in {"done", "stopped", "error"}:
        return
    save_computer_session(
        settings,
        thread_id=str(thread_id),
        task_id=str(result.get("task_id") or ""),
        goal=goal,
        status=status,
        screenshot_id=str(result.get("screenshot_id") or ""),
    )


async def exec_computer_retry(settings: Settings, arg: str) -> str:
    """Retry a terminal task as a fresh linked attempt."""
    prepared = prepare_computer_retry(settings, arg)
    if not prepared.get("ok"):
        return str(prepared.get("message") or prepared.get("error") or "重试失败")
    if prepared.get("deduplicated"):
        return f"任务 {prepared.get('task_id')} 已接收，无需重复启动。"
    return await exec_computer_task(
        settings,
        str(prepared.get("goal") or ""),
        task_id=str(prepared.get("task_id") or ""),
    )


async def exec_computer_stop(settings: Settings, _arg: str) -> str:
    """Immediately cancel the active Computer Use task."""
    from conveyor.desktop.desktop_computer_requests import cancel_computer_task, get_active_task

    if not settings.conveyor_computer_use_enabled:
        return "Computer Use 未启用。"
    task = get_active_task(settings)
    if not task:
        return "没有正在运行的 Computer Use 任务。"
    res = cancel_computer_task(settings, task["task_id"], reason="operator_stop")
    if res.get("ok"):
        return f"🛑 已取消任务 {task['task_id']}。"
    return f"取消失败: {res.get('error')}"
