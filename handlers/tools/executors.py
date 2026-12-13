"""handlers/tools/executors.py — deterministic tool implementations.

Each executor is async (settings, arg) -> str. Uses argument arrays,
timeouts, redact_text + truncate. Never prints env vars or secrets.
"""
from __future__ import annotations

import json
import logging
import os
import socket

from conveyor.core.config import Settings
from handlers.ops import _load_snapshot, _ps_snapshot, _htop_snapshot, _run, _safe_truncate
from handlers.tools.registry import DangerLevel, ToolSpec, register_tool

logger = logging.getLogger(__name__)

_CONVEYOR_SERVICES = (
    "conveyor-telegram-bot",
    "conveyor-feishu-bot",
    "conveyor-maintain.timer",
)


async def exec_load(_settings: Settings, _arg: str) -> str:
    return await _load_snapshot()


async def exec_ps(_settings: Settings, arg: str) -> str:
    from handlers.ops import format_ps_output
    return await format_ps_output(arg)


async def exec_disk(_settings: Settings, _arg: str) -> str:
    host = socket.gethostname() or "?"
    df_paths = [p for p in ("/", "/srv", "/opt") if os.path.isdir(p)]
    df = (
        await _run(["df", "-h", *df_paths])
        if df_paths
        else "(no mount points)"
    )
    body = (
        "💾 磁盘使用快照\n\n"
        f"主机: {host}\n\n"
        f"{df or '(df 不可用)'}\n\n"
        "说明: bot 服务所在机器的本地 df 输出。"
    )
    return _safe_truncate(body)


async def exec_logs(_settings: Settings, arg: str) -> str:
    """Tail recent journal lines for conveyor systemd units."""
    limit = 30
    if arg.strip().isdigit():
        limit = max(5, min(100, int(arg.strip())))
    service = _CONVEYOR_SERVICES[0]
    if arg.strip() and not arg.strip().isdigit():
        candidate = arg.strip().split()[0]
        if candidate in _CONVEYOR_SERVICES or candidate.startswith("conveyor"):
            service = candidate
    lines = await _run(
        [
            "journalctl",
            "-u",
            service,
            "-n",
            str(limit),
            "--no-pager",
            "-o",
            "short-iso",
        ],
        timeout=8.0,
    )
    if not lines:
        lines = "(journalctl 不可用或无日志)"
    body = (
        f"📋 服务日志 ({service}, 最近 {limit} 行)\n\n"
        f"{_safe_truncate(lines, 3000)}\n\n"
        "说明: 来自 bot 主机 journalctl，已 redact。"
    )
    return _safe_truncate(body)


async def exec_service_status(_settings: Settings, _arg: str) -> str:
    sections: list[str] = ["🔧 Conveyor 服务状态\n"]
    for unit in _CONVEYOR_SERVICES:
        active = await _run(["systemctl", "is-active", unit]) or "unknown"
        enabled = await _run(["systemctl", "is-enabled", unit]) or "unknown"
        sections.append(f"  {unit}: active={active}, enabled={enabled}")
    sections.append("\n说明: bot 主机 systemd 本地查询。")
    return _safe_truncate("\n".join(sections))


async def exec_git_status(settings: Settings, _arg: str) -> str:
    root = settings.codex_workspace_root
    if not root.is_dir():
        return f"工作区不存在: {root}"
    branch = await _run(["git", "-C", str(root), "branch", "--show-current"]) or "?"
    status = await _run(["git", "-C", str(root), "status", "--short"]) or "(clean)"
    diff_stat = await _run(["git", "-C", str(root), "diff", "--stat"]) or ""
    body = (
        "📦 Git 状态\n\n"
        f"路径: {root}\n"
        f"分支: {branch}\n\n"
        "变更文件:\n"
        f"{status}\n"
    )
    if diff_stat.strip():
        body += f"\nDiff stat:\n{diff_stat}\n"
    body += "\n说明: workspace 本地 git，不含未追踪 secret 文件内容。"
    return _safe_truncate(body)


async def exec_htop(_settings: Settings, _arg: str) -> str:
    return await _htop_snapshot()


# Friendly restart aliases used by both /restart and the natural-language
# intent router. Mapping is identical to handlers/tools/restart_aliases.py
# but duplicated here intentionally so executors.py has no upward
# dependency on the intent layer (executors must stay callable from
# any entry point, not just /restart).
RESTART_ALIASES: dict[str, str] = {
    "telegram": "conveyor-telegram-bot",
    "feishu": "conveyor-feishu-bot",
    "maintain": "conveyor-maintain.timer",
}

# Chinese-friendly aliases that resolve to the same units.
RESTART_ALIASES_ZH: dict[str, str] = {
    "飞书": "conveyor-feishu-bot",
    "电报": "conveyor-telegram-bot",
    "tg": "conveyor-telegram-bot",
    "维护": "conveyor-maintain.timer",
}


async def exec_scheduler_status(_settings: Settings, _arg: str) -> str:
    from scripts.scheduler_probe import scheduler_status_report
    return scheduler_status_report()


async def exec_scheduler_probe(_settings: Settings, _arg: str) -> str:
    from scripts.scheduler_probe import scheduler_probe_dry_run
    return scheduler_probe_dry_run()


async def exec_scheduler_probe_live(_settings: Settings, _arg: str) -> str:
    from scripts.scheduler_probe import scheduler_probe_live
    return scheduler_probe_live()


async def exec_service_restart(_settings: Settings, arg: str) -> str:
    """Dangerous: restart a conveyor systemd unit. Requires confirmation.

    No implicit default: an empty or unknown arg is refused without
    touching systemctl. Natural-language intent must resolve to a
    concrete unit before reaching this executor; ambiguous requests
    get a usage reply instead.
    """
    raw = (arg or "").strip().lower()
    if not raw:
        return (
            "未指定可重启的服务。请使用 /restart telegram|feishu|maintain，"
            "或在自然语言里明确写目标，例如「重启 feishu bot」「重启 telegram 服务」。"
        )
    unit = RESTART_ALIASES.get(raw) or RESTART_ALIASES_ZH.get(raw) or raw
    if unit not in _CONVEYOR_SERVICES:
        allowed = ", ".join(_CONVEYOR_SERVICES)
        return f"只允许重启以下服务: {allowed}\n（未知单元 {unit!r} 已拒绝）"
    result = await _run(["sudo", "systemctl", "restart", unit], timeout=15.0)
    active = await _run(["systemctl", "is-active", unit]) or "unknown"
    body = (
        f"🔄 已请求重启 {unit}\n"
        f"当前状态: active={active}\n"
    )
    if result:
        body += f"\n{result}\n"
    return _safe_truncate(body)


async def exec_queue_status(_settings: Settings, _arg: str) -> str:
    """Return Codex job queue status."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    return await queue.get_queue_status()


async def exec_nodes_status(_settings: Settings, _arg: str) -> str:
    """List known execution nodes and their capabilities.

    Integrates live heartbeat status for the desktop node if available.
    """
    import time
    from nodes.registry import list_nodes
    from nodes.types import format_node_block, NodeStatus, NodeType

    nodes = list_nodes(_settings)
    if not nodes:
        return "🖥  执行节点\n\n(没有可用节点)"
    lines = ["🖥  Execution nodes", ""]
    
    desktop_node = None
    for node in nodes:
        lines.append(format_node_block(node))
        if node.node_type == NodeType.DESKTOP:
            desktop_node = node
            if node.status == NodeStatus.ONLINE:
                now = time.time()
                if node.last_seen_at is not None:
                    seconds_ago = max(0, int(now - node.last_seen_at))
                    lines.append(f"  last_seen: {seconds_ago}s ago")
                agent_state = node.metadata.get("agent_state", "idle")
                lines.append(f"  agent_state: {agent_state}")
        lines.append("")

    if desktop_node is not None:
        if desktop_node.status == NodeStatus.OFFLINE:
            lines.append("说明: Desktop node is configured but no fresh heartbeat has been received.")

    return _safe_truncate("\n".join(lines))


def _truncate_display_path(path: str, *, max_len: int = 96) -> str:
    if len(path) <= max_len:
        return path
    return "..." + path[-(max_len - 3):]


def _format_latest_screenshot_block(latest: dict | None) -> list[str]:
    if not latest:
        return ["Latest local screenshot: (none yet)"]
    lines = ["Latest local screenshot:"]
    lines.append(f"- id: {latest.get('screenshot_id', '?')}")
    if latest.get("created_at"):
        lines.append(f"- created: {latest['created_at']}")
    width = latest.get("width")
    height = latest.get("height")
    if width is not None and height is not None:
        lines.append(f"- size: {width}x{height}")
    if latest.get("bytes") is not None:
        lines.append(f"- bytes: {latest['bytes']}")
    sha = latest.get("sha256")
    if isinstance(sha, str) and sha:
        lines.append(f"- sha256: {sha[:12]}...")
    if latest.get("path"):
        lines.append(f"- path: {_truncate_display_path(str(latest['path']))}")
    if latest.get("metadata_path"):
        lines.append(f"- metadata: {_truncate_display_path(str(latest['metadata_path']))}")
    return lines


async def _observe_tool_stub(_settings: Settings, _arg: str) -> str:
    """Refuse a direct registry call instead of pretending it ran.

    These tools need the inbound message and the outbound port, which only
    ``handlers.tools.runner``'s chat path has; it dispatches them to
    ``handlers.tools.observe_tools`` before reaching the registry. The
    ToolSpec stays registered because its danger level and keywords drive
    confirmation and intent matching.
    """
    raise RuntimeError(
        "desktop observe/upload tools must be invoked through chat routing "
        "(handlers.tools.runner), not the tool registry"
    )


async def exec_desktop_screenshot_status(settings: Settings, _arg: str) -> str:
    """Read-only desktop screenshot observe status (P5.2)."""
    import time
    from conveyor.desktop.desktop_screenshot import (
        helper_configuration_error,
        latest_screenshot_metadata,
        resolve_helper_path,
        resolve_screenshot_dir,
    )
    from nodes.registry import list_nodes
    from nodes.types import NodeStatus, NodeType

    from conveyor.desktop.desktop_observe_requests import list_recent_observe_requests

    disclaimer = [
        "This command does not capture a screenshot or upload.",
        "Run `python desktop_agent.py --observe-once` on the Mac for local one-shot capture.",
        "Use /observe_request to create a remote observe request (P5.3+).",
        "Use /observe_preview or natural language like `截图看看我电脑现在是什么` for auto thumbnail delivery (P5.4.3).",
        "Mac agent must run `python desktop_agent.py --poll-observe` to fulfill requests.",
        "P5.4 thumbnail upload is available when CONVEYOR_DESKTOP_UPLOAD_ENABLED=true.",
        "This status command itself does not capture or upload.",
    ]

    lines = [
        "Desktop Screenshot Observe (P5.4)",
        "",
        *disclaimer,
        "",
    ]

    helper_error = helper_configuration_error(settings)
    if helper_error == "screenshot_helper_not_configured":
        lines.extend([
            "Status: helper not configured",
            "",
            "Set CONVEYOR_DESKTOP_SCREENSHOT_HELPER to an absolute path, for example:",
            "  /usr/local/bin/capture-screen-helper",
        ])
        return _safe_truncate("\n".join(lines))

    if helper_error == "screenshot_helper_path_not_absolute":
        lines.extend([
            "Status: helper path must be absolute",
            "",
            "CONVEYOR_DESKTOP_SCREENSHOT_HELPER must be an absolute path.",
            "Relative helper paths are refused for safety.",
        ])
        return _safe_truncate("\n".join(lines))

    helper = resolve_helper_path(settings)
    screenshot_dir = resolve_screenshot_dir(settings)
    lines.extend([
        "Status: helper configured",
        f"Screenshot dir: {_truncate_display_path(str(screenshot_dir))}",
        (
            "Upload: enabled in config but ignored in P5.2"
            if settings.conveyor_desktop_screenshot_allow_upload
            else "Upload: disabled in P5.2"
        ),
        "",
    ])
    if helper is not None:
        lines.append(f"Helper: {_truncate_display_path(str(helper))}")
        lines.append("")

    desktop_nodes = [n for n in list_nodes(settings) if n.node_type == NodeType.DESKTOP]
    if desktop_nodes:
        node = desktop_nodes[0]
        if node.status == NodeStatus.ONLINE:
            last_seen = "unknown"
            if node.last_seen_at is not None:
                last_seen = f"{max(0, int(time.time() - node.last_seen_at))}s ago"
            lines.extend([
                f"Desktop agent: online ({node.node_id})",
                f"Last seen: {last_seen}",
            ])
        else:
            lines.extend([
                f"Desktop agent: offline ({node.node_id})",
                "Heartbeat has not been received recently.",
            ])
    else:
        lines.append("Desktop node: not enabled")
    lines.append("")

    recent = list_recent_observe_requests(settings, limit=3)
    if recent:
        lines.append("Recent observe requests:")
        from handlers.tools.observe_tools import _format_request_summary
        for record in recent:
            lines.extend(_format_request_summary(record))
        lines.append("")

    latest = latest_screenshot_metadata(settings)
    lines.extend(_format_latest_screenshot_block(latest))
    return _safe_truncate("\n".join(lines))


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
    step_id = step["step_id"]
    try:
        result = await backend.execute_step(settings, task_id, step_id, normalize_action(action))
        append_trajectory(settings, task_id, {
            "action_type": action.get("action"),
            "action_redacted": redact_computer_action(action),
            "result_ok": True,
            "screenshot_id": (result or {}).get("screenshot_id"),
        })
        set_task_status(settings, task_id, "done", summary="single action executed")
        res_str = json.dumps(result, ensure_ascii=False) if isinstance(result, dict) else str(result)
        return _safe_truncate(f"✅ 动作已执行: {action.get('action')}\n结果: {res_str}")
    except Exception as exc:
        set_task_status(settings, task_id, "error", blocked_reason=str(exc))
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




async def exec_pi_destructive_task(
    settings: Settings,
    arg: str,
    *,
    channel: str = "",
    chat_id: str = "",
    operator_id: str = "",
) -> str:
    """Execute an operator-confirmed destructive/deletion task via PiBackend."""
    import asyncio
    from runner.pi_agent import PiBackend
    from runner.types import JobMode, JobState

    prompt = (arg or "").strip()
    if not prompt:
        return "未提供要执行的任务内容。"

    backend = PiBackend(settings)
    ctx_prefix = ""
    msg_obj = None
    start_options: dict = {}
    if channel and chat_id:
        try:
            from conveyor.agents.agents import instructions_for_chat, profile_block, workspace_for_chat
            from channel.types import InboundMessage
            from handlers.session import build_context_prompt
            ws = workspace_for_chat(settings, channel, chat_id)
            if ws is not None:
                start_options["workspace_root"] = ws
            msg_obj = InboundMessage(
                channel=channel,
                operator_id=operator_id or "web-console",
                chat_id=chat_id,
                message_id=None,
                text=prompt,
            )
            ctx_prefix = (
                profile_block(*instructions_for_chat(settings, channel, chat_id))
                + build_context_prompt(settings, msg_obj)
            )
        except Exception:
            pass


    async def _noop_progress(_text: str) -> None:
        pass

    job = await backend.start(
        JobMode.RUN, f"{ctx_prefix}{prompt}", _noop_progress,
        destructive_confirmed=True, **start_options,
    )
    while job.state == JobState.RUNNING:
        await asyncio.sleep(0.25)
    result_text = job.summary or (f"执行失败：{job.error}" if job.error else (job.last_event or "已确认并执行完成。"))
    if msg_obj is not None:
        try:
            from handlers.session import append_turn_async
            await append_turn_async(settings, msg_obj, prompt, result_text, kind="codex")
        except Exception:
            pass
    return result_text


def register_builtin_tools() -> None:
    """Populate TOOL_REGISTRY. Called once at import."""
    specs = [
        ToolSpec(
            name="load",
            summary="主机负载/内存/CPU/进程快照",
            danger=DangerLevel.READ,
            executor=exec_load,
            keywords=("负载", "load", "vps", "服务器状态", "host status"),
        ),
        ToolSpec(
            name="ps",
            summary="Top 进程 (comm 模式，默认不含 args)",
            danger=DangerLevel.READ,
            executor=exec_ps,
            keywords=("进程", "process", "ps aux"),
        ),
        ToolSpec(
            name="htop",
            summary="top 一帧快照 (htop 是 TUI)",
            danger=DangerLevel.READ,
            executor=exec_htop,
            keywords=("htop", "top 看一下"),
        ),
        ToolSpec(
            name="disk",
            summary="磁盘使用 (/ /srv /opt)",
            danger=DangerLevel.READ,
            executor=exec_disk,
            keywords=("磁盘", "disk", "df", "空间"),
        ),
        ToolSpec(
            name="logs",
            summary="Conveyor 服务 journal 日志",
            danger=DangerLevel.READ,
            executor=exec_logs,
            keywords=("日志", "log", "journal"),
        ),
        ToolSpec(
            name="service_status",
            summary="Conveyor systemd 服务状态",
            danger=DangerLevel.READ,
            executor=exec_service_status,
            keywords=("服务状态", "service status", "systemctl", "还在跑"),
        ),
        ToolSpec(
            name="git_status",
            summary="Workspace git status",
            danger=DangerLevel.READ,
            executor=exec_git_status,
            keywords=("git status", "代码改动", "改了什么"),
        ),
        ToolSpec(
            name="service_restart",
            summary="重启 Conveyor systemd 服务 (需确认)",
            danger=DangerLevel.WRITE,
            executor=exec_service_restart,
            keywords=("重启", "restart service", "restart bot"),
        ),
        ToolSpec(
            name="scheduler_status",
            summary="提醒调度器状态报告",
            danger=DangerLevel.READ,
            executor=exec_scheduler_status,
            keywords=("scheduler", "调度器", "提醒状态"),
        ),
        ToolSpec(
            name="scheduler_probe",
            summary="调度器 dry-run 探测",
            danger=DangerLevel.READ,
            executor=exec_scheduler_probe,
            keywords=("probe", "探针", "dry-run"),
        ),
        ToolSpec(
            name="scheduler_probe_live",
            summary="调度器实时投递测试 (需确认)",
            danger=DangerLevel.WRITE,
            executor=exec_scheduler_probe_live,
            keywords=("probe live", "实时探针"),
        ),
        ToolSpec(
            name="queue.status",
            summary="Codex 任务队列状态",
            danger=DangerLevel.READ,
            executor=exec_queue_status,
            keywords=("队列", "queue", "任务队列"),
        ),
        # Execution-node layer. The Mac agent is optional and reports
        # offline until its heartbeat reaches the VPS control plane.
        ToolSpec(
            name="nodes.status",
            summary="Execution nodes (VPS + optional Mac agent) 状态",
            danger=DangerLevel.READ,
            executor=exec_nodes_status,
            keywords=("节点", "nodes", "host status", "vps + desktop"),
        ),
        ToolSpec(
            name="desktop.screenshot.status",
            summary="Desktop screenshot observe 状态 (P5.2 read-only)",
            danger=DangerLevel.READ,
            executor=exec_desktop_screenshot_status,
            keywords=("screenshot observe", "桌面截图", "截屏状态", "screenshot status"),
        ),
        ToolSpec(
            name="desktop.observe.request",
            summary="Create remote desktop observe request (P5.3 metadata only)",
            danger=DangerLevel.WRITE_SAFE,
            executor=_observe_tool_stub,
            keywords=("observe request", "request screenshot", "remote screenshot"),
        ),
        ToolSpec(
            name="desktop.observe.status",
            summary="Recent observe requests and screenshot metadata (P5.3)",
            danger=DangerLevel.READ,
            executor=_observe_tool_stub,
            keywords=("observe status", "observe requests"),
        ),
        ToolSpec(
            name="desktop.observe.cancel",
            summary="Cancel pending/claimed observe request (P5.3)",
            danger=DangerLevel.WRITE_SAFE,
            executor=_observe_tool_stub,
            keywords=("cancel observe", "observe cancel"),
        ),
        ToolSpec(
            name="desktop.upload.request",
            summary="Create remote desktop thumbnail upload request (P5.4)",
            danger=DangerLevel.WRITE_SAFE,
            executor=_observe_tool_stub,
            keywords=("upload request", "request upload", "observe upload", "screenshot upload"),
        ),
        ToolSpec(
            name="desktop.upload.status",
            summary="Recent upload requests and thumbnail status (P5.4)",
            danger=DangerLevel.READ,
            executor=_observe_tool_stub,
            keywords=("upload status", "upload requests"),
        ),
        ToolSpec(
            name="desktop.upload.cancel",
            summary="Cancel pending/claimed upload request (P5.4)",
            danger=DangerLevel.WRITE_SAFE,
            executor=_observe_tool_stub,
            keywords=("cancel upload", "upload cancel"),
        ),
        ToolSpec(
            name="desktop.upload.resend",
            summary="Resend a completed thumbnail upload to chat (P5.4.2)",
            danger=DangerLevel.WRITE_SAFE,
            executor=_observe_tool_stub,
            keywords=("resend upload", "upload resend", "retry upload"),
        ),
        ToolSpec(
            name="desktop.upload.cleanup",
            summary="Clean up VPS temporary uploaded thumbnails (P5.4)",
            danger=DangerLevel.WRITE_SAFE,
            executor=_observe_tool_stub,
            keywords=("upload cleanup", "cleanup upload"),
        ),
        ToolSpec(
            name="computer.status",
            summary="Computer Use (desktop agent) 状态 — 含 Direct 模式",
            danger=DangerLevel.READ,
            executor=exec_computer_status,
            keywords=("computer use", "桌面", "desktop status", "截屏 status", "direct mode"),
        ),
        ToolSpec(
            name="computer.observe",
            summary="触发一次桌面观察 (screenshot/state 元数据)",
            danger=DangerLevel.READ,
            executor=exec_computer_observe,
            keywords=("computer observe", "桌面观察", "看一眼电脑", "observe desktop"),
        ),
        ToolSpec(
            name="computer.action",
            summary="执行单个桌面动作 (click/type/hotkey/scroll/wait)",
            danger=DangerLevel.WRITE_SAFE,
            executor=exec_computer_action,
            keywords=("computer action", "桌面动作", "点一下", "敲一下"),
        ),
        ToolSpec(
            name="computer.task",
            summary="运行 Codex 动作循环完成桌面目标 (需授权)",
            danger=DangerLevel.WRITE,
            executor=exec_computer_task,
            keywords=("computer task", "操作电脑", "帮我点", "打开", "在电脑上"),
        ),
        ToolSpec(
            name="computer.stop",
            summary="立即取消正在运行的 Computer Use 任务",
            danger=DangerLevel.WRITE_SAFE,
            executor=exec_computer_stop,
            keywords=("computer stop", "停止操作", "取消电脑任务", "stop computer"),
        ),
        ToolSpec(
            name="computer.retry",
            summary="将失败或停止的 Computer Use 任务作为新 attempt 重试",
            danger=DangerLevel.WRITE,
            executor=exec_computer_retry,
            keywords=("computer retry", "重试电脑任务", "恢复电脑任务", "resume computer"),
        ),
        ToolSpec(
            name="pi.destructive_task",
            summary="检测到删除/卸载等破坏性操作，确认后将由 Pi 执行",
            danger=DangerLevel.DESTRUCTIVE,
            executor=exec_pi_destructive_task,
        ),
    ]
    for spec in specs:
        register_tool(spec)


register_builtin_tools()
