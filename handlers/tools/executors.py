"""handlers/tools/executors.py — deterministic tool implementations.

Each executor is async (settings, arg) -> str. Uses argument arrays,
timeouts, redact_text + truncate. Never prints env vars or secrets.
"""
from __future__ import annotations

import logging
import os
import socket

from conveyor.core.config import Settings
from handlers.ops import _load_snapshot, _htop_snapshot, _run, _safe_truncate
from handlers.tools.computer_tools import (
    _format_loop_result,
    _computer_app_capability,
    exec_computer_status,
    exec_computer_observe,
    exec_computer_action,
    _computer_task_preflight,
    prepare_computer_task,
    prepare_computer_retry,
    exec_computer_task_for_chat,
    exec_computer_task,
    _remember_desktop_session,
    exec_computer_retry,
    exec_computer_stop,
)
from conveyor.core.tool_registry import DangerLevel, ToolSpec, register_tool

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


PI_LANE_BUSY_TEXT = "现在有别的任务在执行，还没有删除任何东西。等它结束后再点一次「批准」；如果卡片过期了，请重新发一次删除请求。"
PI_LANE_BUSY_RACE_TEXT = "现在有别的任务在执行，没有删除任何东西。请重新发一次删除请求。"


def pi_lane_busy(settings: Settings) -> bool:
    """True when a job holds the lane a Pi run would start in (the rule PiBackend.start enforces)."""
    from runner.pi_agent import PiBackend
    try:
        return PiBackend(settings).running_job_id() is not None
    except Exception:
        # A broken backend fails in the executor, where run_tool reports it as usual.
        return False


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
    from conveyor.core.action_result import ActionResult
    from conveyor.core.redaction import truncate
    from runner.operators.run import LaneBusyError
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
            from conveyor.agents.chat_session import build_context_prompt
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

    try:
        job = await backend.start(
            JobMode.RUN, f"{ctx_prefix}{prompt}", _noop_progress,
            destructive_confirmed=True, **start_options,
        )
    except LaneBusyError:
        # Another job took the lane after the approval check; nothing ran.
        result = ActionResult(PI_LANE_BUSY_RACE_TEXT, ok=False)
    except Exception as exc:
        # The job never started (for example the prompt is too long); nothing ran.
        reason = truncate(str(exc) or type(exc).__name__, 200)
        result = ActionResult(f"删除没有开始，没有删除任何东西。原因：{reason}", ok=False)
    else:
        while job.state == JobState.RUNNING:
            await asyncio.sleep(0.25)
        if job.state == JobState.COMPLETED:
            result = ActionResult(job.summary or job.last_event or "已确认并执行完成。", ok=True)
        else:
            # Stopped by a limit, a failure or a cancel: earlier deletions may have happened.
            reason = "已取消" if job.state == JobState.CANCELLED else (job.error or job.last_event or "未知原因")
            result = ActionResult(
                f"删除没有完成，可能已经删掉一部分。请先检查，再重新发送删除请求。原因：{reason}", ok=False,
            )
    if msg_obj is not None:
        try:
            from conveyor.agents.chat_session import append_turn
            # Web writes its own transcript rows (decide_tool_approval / WebChatPort);
            # other channels rely on the mirror.
            append_turn(
                settings, msg_obj, prompt, str(result),
                kind="codex", mirror_transcript=channel != "web",
            )
        except Exception:
            pass
    return result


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
