"""Diagnose, restart, audit, deploy and host tool handlers."""
from __future__ import annotations

import asyncio
import json

from conveyor.core.redaction import truncate
from handlers.tools.restart_aliases import RESTART_USAGE, resolve_restart_alias

from .base import _int_arg

async def _diagnose(msg, port, runner, settings, arg):
    from handlers.tools.runner import handle_diagnose_command
    await handle_diagnose_command(msg, port, runner, settings, arg)


async def _restart(msg, port, _runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    unit = resolve_restart_alias(arg)
    if unit is None:
        await port.reply(msg, RESTART_USAGE)
        return
    await _invoke_tool(msg, port, settings, "service_restart", unit)


async def _audit_tools(msg, port, _runner, settings, arg):
    from conveyor.core.tool_audit import read_audit_tail
    from conveyor.core.redaction import redact_text, truncate
    n = _int_arg(arg.strip().split()[0] if arg.strip() else "", default=10, lo=1, hi=50)
    records = read_audit_tail(settings, n)
    if not records:
        await port.reply(msg, "暂无工具审计日志。")
        return
    lines = [f"工具审计 (最近 {len(records)} 条):", ""]
    for rec in records:
        ts = rec.get("timestamp", "?")
        action = rec.get("action", "?")
        tool = rec.get("tool_name", "?")
        danger = rec.get("danger", "?")
        arg_preview = rec.get("arg", "")
        line = f"  {ts} | {action} | {tool} ({danger})"
        if arg_preview:
            line += f" arg={arg_preview}"
        lines.append(truncate(redact_text(line), 500))
    lines.append("\n路径: audit/tools.log（已 redact）")
    await port.reply(msg, truncate("\n".join(lines)))


def _deploy_status_report(settings) -> str:
    """Show last deploy status from .deploy-status.json + live service info."""
    import shutil
    import subprocess
    from pathlib import Path

    status_file = Path(".deploy-status.json")
    lines = ["📦 部署状态", ""]

    # Read .deploy-status.json
    if status_file.exists():
        try:
            data = json.loads(status_file.read_text(encoding="utf-8"))
            lines.append(f"部署时间: {data.get('deployed_at', '—')}")
            lines.append(f"来源: {data.get('source', '—')}")
            lines.append(f"Git SHA: {data.get('git_sha', '—')}")
            ref = data.get("git_ref", "")
            if ref:
                lines.append(f"Git Ref: {ref}")
            run_id = data.get("run_id", "")
            if run_id:
                lines.append(f"Run ID: {run_id}")
            lines.append(f"Smoke: {data.get('smoke', '—')}")
            svc = data.get("services", {})
            lines.append(f"Telegram: {svc.get('telegram', '—')}")
            lines.append(f"Feishu: {svc.get('feishu', '—')}")
            if data.get("rollback_attempted"):
                lines.append("⚠️ 上次部署触发了回滚")
        except (json.JSONDecodeError, OSError) as exc:
            lines.append(f"状态文件读取失败: {exc}")
    else:
        lines.append("暂无部署状态记录")

    # Live runtime info
    lines.append("")
    lines.append("── 当前运行时 ──")

    # Git info
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        lines.append(f"当前 Git SHA: {sha}")
    except Exception:
        lines.append("当前 Git SHA: (unknown)")

    try:
        ref = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        lines.append(f"当前分支: {ref}")
    except Exception:
        pass

    # Progress mode
    lines.append(f"Progress mode: {settings.conveyor_progress_mode}")

    # Live service status (safe, read-only)
    if shutil.which("systemctl"):
        for svc_name in ("conveyor-telegram-bot", "conveyor-feishu-bot"):
            try:
                result = subprocess.run(
                    ["systemctl", "is-active", svc_name],
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=5, check=False,
                )
                state = (result.stdout or "").strip() or "unknown"
            except Exception:
                state = "(timeout)"
            lines.append(f"{svc_name}: {state}")
    else:
        lines.append("systemctl 不可用，服务状态未知")

    return "\n".join(lines)


async def _deploy_status(msg, port, _runner, settings, _arg):
    # git and systemctl are synchronous. Run the report off the loop.
    text = await asyncio.to_thread(_deploy_status_report, settings)
    await port.reply(msg, text)


def _deploy_verify_report(settings) -> list[str]:
    """P5.2 deployment-readiness lines before the async status tail."""
    import subprocess
    from conveyor.desktop.desktop_screenshot import (
        helper_configuration_error,
        latest_screenshot_metadata,
        resolve_helper_path,
        resolve_screenshot_dir,
    )
    from nodes.registry import list_nodes
    from nodes.types import NodeStatus, NodeType

    lines = ["P5.2/P5.3 Deploy Verify", ""]

    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        lines.append(f"Git SHA: {sha}")
    except Exception:
        lines.append("Git SHA: (unknown)")

    helper_error = helper_configuration_error(settings)
    if helper_error == "screenshot_helper_not_configured":
        lines.append("Helper: not configured")
    elif helper_error == "screenshot_helper_path_not_absolute":
        lines.append("Helper: configured but path is not absolute")
    else:
        helper = resolve_helper_path(settings)
        lines.append(f"Helper: configured ({helper})")

    screenshot_dir = resolve_screenshot_dir(settings)
    lines.append(
        f"Screenshot dir: {'exists' if screenshot_dir.is_dir() else 'missing'} "
        f"({screenshot_dir})"
    )

    from handlers.tools.observe_tools import upload_temp_dir_configuration_error, resolve_upload_temp_dir
    temp_dir_err = upload_temp_dir_configuration_error(settings)
    upload_dir = resolve_upload_temp_dir(settings)
    if temp_dir_err:
        lines.append(f"Upload temp dir: invalid ({temp_dir_err})")
    else:
        lines.append(
            f"Upload temp dir: {'exists' if upload_dir.is_dir() else 'missing'} "
            f"({upload_dir})"
        )

    latest = latest_screenshot_metadata(settings)
    if latest:
        lines.append(f"Latest metadata: {latest.get('screenshot_id', '?')}")
        if latest.get("created_at"):
            lines.append(f"  created: {latest['created_at']}")
        if latest.get("bytes") is not None:
            lines.append(f"  bytes: {latest['bytes']}")
    else:
        lines.append("Latest metadata: (none)")

    desktop_nodes = [n for n in list_nodes(settings) if n.node_type == NodeType.DESKTOP]
    if desktop_nodes:
        node = desktop_nodes[0]
        state = "online" if node.status == NodeStatus.ONLINE else "offline"
        lines.append(f"Desktop node: {state} ({node.node_id})")
    else:
        lines.append("Desktop node: not enabled")

    from conveyor.desktop.desktop_observe_requests import observe_requests_path

    observe_path = observe_requests_path(settings)
    lines.append(f"Observe request store: {observe_path}")

    lines.extend([
        "",
        "This command does not capture a screenshot.",
        "Local one-shot: python desktop_agent.py --observe-once",
        "Remote observe: /observe_request (chat) + python desktop_agent.py --poll-observe (Mac)",
        "",
        "── Screenshot / observe status detail ──",
    ])
    return lines


async def _deploy_verify(msg, port, _runner, settings, _arg):
    """P5.2 deployment-readiness check for desktop screenshot observe."""
    from handlers.tools.executors import exec_desktop_screenshot_status

    lines = await asyncio.to_thread(_deploy_verify_report, settings)
    status_text = await exec_desktop_screenshot_status(settings, "")
    lines.append(status_text)
    await port.reply(msg, truncate("\n".join(lines), 3500))


async def _tool_disk(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "disk", arg))


async def _tool_logs(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "logs", arg))


async def _tool_service_status(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "service_status", arg))


async def _tool_git_status(msg, port, _runner, settings, arg):
    from handlers.tools.runner import run_tool
    await port.reply(msg, await run_tool(settings, "git_status", arg))
