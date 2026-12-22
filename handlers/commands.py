"""handlers/commands.py — channel-agnostic command dispatch (003 P1).

Single source of truth for every /<cmd> the bot supports. Each
spec receives an InboundMessage + OutboundPort and produces
zero or more replies. Telegram and Feishu adapters call
`run_command()` after parsing; neither adapter hard-codes a list.

Adapters that don't support a given command simply skip its
entry from their set_my_commands / help text.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

from channel.types import InboundMessage, OutboundPort
from conveyor.core.config import Settings
from conveyor.core.redaction import truncate
from runner import CodexRunner
from scripts.auto_maintain import run_maintenance
from scripts.diagnostics import diagnostics_report
from scripts.doctor import (
    check_disk,
    check_latest_job,
    check_runtime_dirs,
    check_workspace,
)
from scripts.harness_common import check_provider_models, check_systemd_active
from scripts.job_audit import run_job_audit
from scripts.log_summary import summarize_log
from scripts.metadata_report import metadata_report
from scripts.metrics_report import metrics_report
from scripts.rate_limit_report import rate_limit_report
from scripts.security_audit import run_security_audit
from scripts.smoke import run_smoke
from scripts.edit_harness import run_edit_harness
from scripts.health_snapshot import health_snapshot
from handlers import ops as ops_handlers
from handlers import goal_commands as goal_cmds
from handlers.tools.restart_aliases import RESTART_USAGE, resolve_restart_alias
from handlers.command_groups.base import (
    CommandHandler,
    CommandSpec,
    _int_arg,
    _join_arg,
)
from handlers.command_groups.google import (
    _gmail_status,
    _gmail_recent,
    _gmail_search,
    _gmail_read,
    _email_send,
    _google_status,
    _auth_google,
    _google_revoke,
    _calendar_status,
    _calendar_today,
    _calendar_tomorrow,
    _calendar_week,
    _calendar_search,
    _calendar_freebusy,
    _calendar_create,
    _contacts_search,
)
from handlers.command_groups.github import (
    _github_status,
    _github_issues,
    _github_issue,
    _github_prs,
    _github_pr,
    _github_ci,
    _github_create_issue,
    _github_comment,
)
from handlers.command_groups.planning import (
    _brief_today,
    _brief_tomorrow,
    _brief_settings,
    _brief_enable,
    _brief_disable,
    _brief_probe,
    _plan_today,
    _plan_dev,
    _plan_health,
    _plan_triage,
    _plan_schedule,
    _planners,
    _scheduler_status,
    _scheduler_probe,
    _scheduler_probe_live,
)
from handlers.command_groups.projects import (
    _projects,
    _project_add,
    _project_use,
    _project_show,
    _project_remove,
    _project_progress,
    _project_status,
    _project_health,
    _project_roadmap,
    _project_next,
    _project_release_checklist,
    _project_brief,
    _setup,
    _setup_status,
    _setup_check,
    _setup_project,
    _setup_gmail,
    _setup_google,
    _setup_github,
    _project_export,
    _project_export_all,
    _project_import,
    _project_template,
)
from handlers.command_groups.knowledge import (
    _files_roots,
    _files_search,
    _files_read,
    _kb_index,
    _kb_status,
    _kb_search,
    _project_docs,
    _kb_collect_facts,
    _web_fetch,
    _web_text,
    _web_headers,
    _web_search,
    _research,
    _project_research,
)
from handlers.command_groups.personal import (
    _note,
    _notes,
    _remind,
    _reminders,
    _watch,
    _watches,
    _unwatch,
    _teammate,
    _pulse,
)
from handlers.command_groups.computer import (
    _COMPUTER_TASKS,
    _nodes,
    _node_status,
    _computer_status,
    _computer_task,
    _launch_computer_task,
    _computer_retry,
    _computer_stop,
    _computer_screenshot,
    _computer_observe,
    _computer_action,
    _computer_arm,
    _computer_log,
    _desktop_screenshot_status,
    _observe_request,
    _observe_preview,
    _observe_status,
    _observe_cancel,
    _observe_upload,
    _screenshot_upload,
    _upload_status,
    _upload_resend,
    _upload_cancel,
    _upload_cleanup,
)
from handlers.command_groups.help import (
    _TOOL_SLASH,
    _TOOL_EXAMPLES,
    _tools,
    _help,
    _commands,
    _nl_help,
    TOOL_REGISTRY,
    DangerLevel,
)

# Mirrors runner-side constants; keep near command logic that needs them.
DATE_ARG_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---- Built-in commands ----------------------------------------------------

async def _status(msg, port, runner, _settings, _arg):
    await port.reply(msg, runner.status_text())


async def _last(msg, port, runner, _settings, _arg):
    await port.reply(msg, runner.last_text())


async def _cancel(msg, port, runner, _settings, _arg):
    await port.reply(msg, await runner.cancel())


async def _diff(msg, port, runner, _settings, _arg):
    full_diff = await runner.diff_text()
    # On Feishu, send a structured card (Apply / Discard / Status)
    # as a fresh message, then send the full diff as a follow-up
    # text reply. Telegram still gets the original text-only path.
    if msg.channel == "feishu" and hasattr(port, "send_card"):
        try:
            from channel.feishu_cards import diff_preview_card
            await port.send_card(msg, diff_preview_card(
                job_id=str(getattr(getattr(runner, "current_job", None), "id", "") or ""),
                diff_summary=full_diff,
            ))
        except Exception:
            pass
    await port.reply(msg, full_diff)


async def _discard(msg, port, runner, _settings, _arg):
    await port.reply(msg, await runner.discard_last_job())


async def _apply(msg, port, runner, _settings, _arg):
    await port.reply(msg, await runner.apply_last_job())


async def _jobs(msg, port, runner, _settings, arg):
    limit = _int_arg(arg, default=8, lo=1, hi=30)
    await port.reply(msg, runner.jobs_text(limit))


async def _clean(msg, port, runner, _settings, arg):
    keep = _int_arg(arg, default=20, lo=1, hi=200)
    await port.reply(msg, await runner.clean_old_jobs(keep))


async def _maintain(msg, port, _runner, settings, arg):
    keep = _int_arg(arg, default=50, lo=1, hi=500)
    try:
        outcome = await run_maintenance(".env", "conveyor-telegram-bot", clean_threshold=100, keep=keep)
    except Exception as exc:
        await port.reply(msg, f"maintain 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, outcome.summary)


async def _doctor(msg, port, _runner, settings, _arg):
    results = [
        check_systemd_active("conveyor-telegram-bot"),
        check_workspace(settings),
        check_provider_models(settings),
        check_disk(settings.codex_task_root),
    ]
    results.extend(check_runtime_dirs(settings))
    results.extend(check_latest_job(settings))
    lines = [r.line() for r in results]
    await port.reply(msg, "\n".join(lines))


async def _diag(msg, port, _runner, _settings, arg):
    since = _join_arg(arg) or "1 hour ago"
    try:
        text = diagnostics_report(".env", "conveyor-telegram-bot", since, metrics_limit=20)
    except Exception as exc:
        await port.reply(msg, f"diag 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, text)


async def _security(msg, port, _runner, _settings, arg):
    since = _join_arg(arg) or "1 hour ago"
    try:
        results = run_security_audit(".env", "conveyor-telegram-bot", since)
    except Exception as exc:
        await port.reply(msg, f"security 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, "\n".join(r.line() for r in results))


async def _ratelimit(msg, port, _runner, _settings, arg):
    limit = _int_arg(arg, default=5, lo=1, hi=20)
    await port.reply(msg, rate_limit_report(".env", limit))


async def _audit(msg, port, _runner, _settings, arg):
    stale = _int_arg(arg, default=90, lo=1, hi=24 * 60)
    try:
        results = run_job_audit(".env", stale)
    except Exception as exc:
        await port.reply(msg, f"audit 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, "\n".join(r.line() for r in results))


async def _log(msg, port, _runner, _settings, arg):
    selector = _join_arg(arg) or "latest"
    try:
        text = summarize_log(".env", selector, limit=12)
    except Exception as exc:
        await port.reply(msg, f"log 没读成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, text)


async def _meta(msg, port, _runner, _settings, arg):
    selector = _join_arg(arg) or "latest"
    try:
        text = metadata_report(".env", selector)
    except Exception as exc:
        await port.reply(msg, f"meta 没读成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, text)


async def _metrics(msg, port, _runner, _settings, arg):
    limit = _int_arg(arg, default=20, lo=1, hi=100)
    await port.reply(msg, metrics_report(".env", limit))


def _health_summary(snapshot: dict) -> str:
    latest = snapshot.get("latest_job") if isinstance(snapshot.get("latest_job"), dict) else {}
    metrics = snapshot.get("metrics") if isinstance(snapshot.get("metrics"), dict) else {}
    checks = snapshot.get("checks") if isinstance(snapshot.get("checks"), dict) else {}
    offline = checks.get("offline_harnesses", [])
    offline_status = " ".join(
        f"{item.get('name')}={'ok' if item.get('ok') else 'fail'}"
        for item in offline
        if isinstance(item, dict)
    ) or "none"
    triage = snapshot.get("triage") if isinstance(snapshot.get("triage"), list) else []
    failed_checks = [
        item
        for group in checks.values()
        if isinstance(group, list)
        for item in group
        if isinstance(item, dict) and not item.get("ok")
    ]
    if not snapshot.get("ok"):
        lines = ["Health: failed"]
        if failed_checks:
            lines.append("Failing checks:")
            lines.extend(f"- {item.get('name', 'check')}: {item.get('detail', '')}" for item in failed_checks[:6])
        if triage:
            lines.append("Triage:")
            lines.extend(str(item) for item in triage[:4])
        else:
            lines.append("Triage: Run /diag for details.")
        lines.append(
            f"Recent: jobs={metrics.get('count', 0)} success={metrics.get('success_rate', 0)}%"
            f" rate_limits={metrics.get('rate_limit_hits', 0)}"
        )
        return "\n".join(lines)

    lines = [
        f"Health: {'ok' if snapshot.get('ok') else 'failed'}",
        f"Latest: {latest.get('id', '(none)')} · {latest.get('state', 'unknown')} · {latest.get('summary', '')}",
        f"Recent: jobs={metrics.get('count', 0)} success={metrics.get('success_rate', 0)}%"
        f" rate_limits={metrics.get('rate_limit_hits', 0)}",
        f"Offline: {offline_status}",
    ]
    if triage:
        lines.append("Triage:")
        lines.extend(str(item) for item in triage[:4])
    else:
        lines.append("Triage: No failing checks.")
    return "\n".join(lines)


async def _health(msg, port, _runner, _settings, arg):
    raw = arg.lower().split()
    compact_json = "json" in raw
    full = "full" in raw
    try:
        snapshot = health_snapshot(
            ".env",
            "conveyor-telegram-bot",
            "1 hour ago",
            metrics_limit=20,
            include_security=full and "nosecurity" not in raw,
            include_offline=full,
        )
    except Exception as exc:
        await port.reply(msg, f"health 没跑成：{truncate(str(exc), 1200)}")
        return
    if compact_json:
        await port.reply(msg, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")))
        return
    await port.reply(msg, _health_summary(snapshot))


async def _smoke(msg, port, _runner, _settings, _arg):
    await port.reply(msg, "开始 smoke。它会跑一条最小 Codex 端到端测试。")
    try:
        code = await run_smoke(".env", "conveyor-telegram-bot", notify=False)
    except Exception as exc:
        await port.reply(msg, f"smoke 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, "smoke 通过。" if code == 0 else "smoke 失败，发 /doctor 看细节。")


async def _editcheck(msg, port, _runner, _settings, _arg):
    await port.reply(msg, "开始 editcheck。它会建临时 repo，让 Codex 真改一个文件，然后自动验收和清理。")
    try:
        outcome = await run_edit_harness(".env", notify=False)
    except Exception as exc:
        await port.reply(msg, f"editcheck 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, outcome.summary)


async def _memory(msg, port, runner, _settings, arg):
    """Optional positional args: [date] [category] (any order)."""
    from handlers.memory_v2_commands import handle
    if await handle(msg, port, _settings, arg):
        return
    date_str: str | None = None
    category: str | None = None
    for raw in (arg.split() if arg else []):
        token = raw.strip()
        if not token:
            continue
        if date_str is None and DATE_ARG_PATTERN.match(token):
            date_str = token
            continue
        lowered = token.lower()
        if category is None and lowered in runner.MEMO_CATEGORIES:
            category = lowered
            continue
    if date_str is not None:
        text = runner.read_journal(date_str, category)
        if not text:
            if category:
                await port.reply(msg, f"没找到或为空：Journal {date_str} 的 ## {category} 段不存在。")
            else:
                await port.reply(msg, f"没找到或为空：Journal {date_str} 还没有。")
            return
        header = f"Journal {date_str}"
        if category:
            header += f" · {category}"
        await port.reply(msg, f"{header}\n{text}")
        return
    text = runner.read_memory(category)
    if not text:
        if category:
            await port.reply(msg, f"今天的 MEMORY.md 里没有 ## {category} 段。")
        else:
            await port.reply(msg, "今天的 MEMORY.md 还是空的。直接发「记 xxx」就能写。")
        return
    header = f"MEMORY.md @ {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    if category:
        header += f" · {category}"
    await port.reply(msg, f"{header}\n{text}")


async def _journal(msg, port, runner, _settings, arg):
    first = arg.strip().split()[0] if arg.strip() else "10"
    limit = _int_arg(first, default=10, lo=1, hi=50)
    files = runner.list_journal(limit)
    if not files:
        await port.reply(msg, "JOURNAL/ 还没有条目。首次 12 点刷新后会出现。")
        return
    lines = [f"Journal (most recent {len(files)}):"]
    for path in files:
        size = path.stat().st_size
        lines.append(f"  {path.name}  ({size} bytes)")
    await port.reply(msg, "\n".join(lines))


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
    from handlers.tools.audit import read_audit_tail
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


async def _deploy_status(msg, port, _runner, settings, _arg):
    """Show last deploy status from .deploy-status.json + live service info."""
    import subprocess
    import shutil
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

    await port.reply(msg, "\n".join(lines))


async def _deploy_verify(msg, port, _runner, settings, _arg):
    """P5.2 deployment-readiness check for desktop screenshot observe."""
    import subprocess
    from conveyor.desktop.desktop_screenshot import (
        helper_configuration_error,
        latest_screenshot_metadata,
        resolve_helper_path,
        resolve_screenshot_dir,
    )
    from handlers.tools.executors import exec_desktop_screenshot_status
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


async def _context(msg, port, _runner, settings, _arg):
    """Show the compact recent session summary for this chat/operator."""
    from handlers.session import get_recent_turns
    turns = get_recent_turns(settings, msg)
    if not turns:
        await port.reply(msg, "暂无会话记录。")
        return
    lines = [f"最近 {len(turns)} 条对话记录：", ""]
    for t in turns:
        user = t.get("user", "")
        assistant = t.get("assistant", "")
        if user:
            lines.append(f"用户: {user}")
        if assistant:
            lines.append(f"助手: {assistant}")
        lines.append("")
    await port.reply(msg, "\n".join(lines))


async def _forget(msg, port, _runner, settings, _arg):
    """Clear this chat/operator session and chat tier history."""
    from handlers.session import clear_session
    from handlers.chat import chat_key, reset
    removed = clear_session(settings, msg)
    reset(chat_key(msg, settings), settings=settings)
    await port.reply(msg, "会话记录与对话历史已清除。")


# P3.8: Queue commands

async def _queue_status(msg, port, _runner, _settings, _arg):
    """Show queue status."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    status = await queue.get_queue_status()
    await port.reply(msg, status)


async def _queue_cancel(msg, port, _runner, _settings, arg):
    """Cancel a queued job by ID."""
    if not arg.strip():
        await port.reply(msg, "用法: /queue_cancel <队列ID>")
        return
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    success, message = await queue.cancel(arg.strip())
    await port.reply(msg, message)


async def _queue_clear(msg, port, _runner, _settings, _arg):
    """Cancel all queued jobs directly."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    count = queue.queue_length
    if count == 0:
        await port.reply(msg, "队列为空，无需清空。")
        return
    # For now, clear directly (WRITE operation)
    cleared = await queue.clear()
    await port.reply(msg, f"已取消所有排队中的任务 ({cleared} 个)")


async def _queue_pause(msg, port, _runner, _settings, _arg):
    """Pause automatic dequeue."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    await queue.pause()
    await port.reply(msg, "队列已暂停，新任务仍可入队但不会自动执行。")


async def _queue_resume(msg, port, _runner, _settings, _arg):
    """Resume automatic dequeue."""
    from handlers.job_queue import get_job_queue
    queue = get_job_queue()
    await queue.resume()
    await port.reply(msg, "队列已恢复，将自动执行下一个任务。")
    # Start the next job if a lane is free. Never on_job_completed() here: with
    # no ids it marks whichever job is running as completed.
    await queue.start_next()


COMMAND_TABLE: dict[str, CommandSpec] = {
    spec.name: spec
    for spec in [
        # Telegram + Feishu
        CommandSpec("status", "当前任务", _status),
        CommandSpec("last", "最近结果", _last),
        CommandSpec("cancel", "中止任务", _cancel),
        CommandSpec("diff", "看最近改动", _diff),
        CommandSpec("apply", "应用最近改动", _apply),
        CommandSpec("discard", "丢弃最近 worktree", _discard),
        CommandSpec("jobs", "最近任务", _jobs, takes_optional_arg=True),
        CommandSpec("memory", "看今天 MEMORY.md", _memory, takes_optional_arg=True),
        CommandSpec("journal", "已归档 journal", _journal, takes_optional_arg=True),
        CommandSpec("health", "健康快照", _health, takes_optional_arg=True),
        CommandSpec("doctor", "后端体检", _doctor),
        CommandSpec("audit", "任务和 worktree 审计", _audit, takes_optional_arg=True),
        CommandSpec("security", "安全审计", _security, takes_optional_arg=True),
        CommandSpec("ratelimit", "最近 429 限流", _ratelimit, takes_optional_arg=True),
        CommandSpec("metrics", "最近任务趋势", _metrics, takes_optional_arg=True),
        CommandSpec("log", "最近 job 日志摘要", _log, takes_optional_arg=True),
        CommandSpec("meta", "job.json 状态", _meta, takes_optional_arg=True),
        CommandSpec("smoke", "端到端验收", _smoke),
        CommandSpec("editcheck", "临时 repo 真改文件", _editcheck),
        CommandSpec("maintain", "自维护检查", _maintain, takes_optional_arg=True),
        CommandSpec("clean", "清理旧任务", _clean, takes_optional_arg=True),
        CommandSpec("diag", "一键诊断包", _diag, takes_optional_arg=True),
        # Fast-path host ops (bypass Codex; run local host commands).
        CommandSpec("load", "本机负载快照 (host)", ops_handlers._load),
        CommandSpec("vps", "同上 (alias of /load)", ops_handlers._vps),
        CommandSpec("htop", "top 快照 (htop-style)", ops_handlers._htop),
        CommandSpec("ps", "进程快照 (comm 模式)", ops_handlers._ps, takes_optional_arg=True),
        CommandSpec("tools", "列出 agent 工具", _tools),
        CommandSpec("disk", "磁盘快照", _tool_disk),
        CommandSpec("logs", "服务 journal 日志", _tool_logs, takes_optional_arg=True),
        CommandSpec("service_status", "Conveyor 服务状态", _tool_service_status),
        CommandSpec("git_status", "Workspace git status", _tool_git_status),
        # P5.0: Execution nodes
        CommandSpec("nodes", "Execution nodes (VPS + optional Mac agent)", _nodes),
        CommandSpec("node_status", "Execution nodes (alias of /nodes)", _node_status),
        CommandSpec(
            "computer_status",
            "Computer Use metadata status and optional App capability",
            _computer_status,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "computer_arm",
            "Arm Direct (hands-free) Computer Use mode for a TTL [minutes]",
            _computer_arm,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "computer_task",
            "Run a hands-free Computer Use task via Codex + local cua-driver",
            _computer_task,
            takes_arg=True,
        ),
        CommandSpec(
            "computer_stop",
            "Cancel the active Computer Use task immediately (kill switch)",
            _computer_stop,
        ),
        CommandSpec(
            "computer_retry",
            "Retry a stopped/failed Computer Use task from a fresh observation",
            _computer_retry,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "computer_resume",
            "Alias of /computer_retry",
            _computer_retry,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "computer_screenshot",
            "One-off desktop observe/screenshot via computer-use backend",
            _computer_screenshot,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "computer_observe",
            "One-off desktop observation (alias of /computer_screenshot)",
            _computer_observe,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "computer_action",
            "Execute a single allow-listed desktop action from JSON",
            _computer_action,
            takes_arg=True,
        ),
        CommandSpec(
            "computer_log",
            "Show Computer Use task trajectory or recent tasks [task_id]",
            _computer_log,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "desktop_screenshot_status",
            "Desktop screenshot observe status (P5.2 read-only)",
            _desktop_screenshot_status,
        ),
        CommandSpec(
            "screenshot_status",
            "Desktop screenshot observe status (alias)",
            _desktop_screenshot_status,
        ),
        CommandSpec(
            "observe_request",
            "Create remote desktop observe request (P5.4.3 supports --preview / auto thumbnail)",
            _observe_request,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "screenshot_request",
            "Create remote desktop observe request (alias)",
            _observe_request,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "request_screenshot",
            "Create remote desktop observe request (alias)",
            _observe_request,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "observe_preview",
            "Create remote desktop observe request with auto thumbnail preview (P5.4.3)",
            _observe_preview,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "screenshot_preview",
            "Create remote desktop observe request with auto thumbnail preview (alias)",
            _observe_preview,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "observe_status",
            "Recent observe requests and metadata (P5.3)",
            _observe_status,
        ),
        CommandSpec(
            "observe_cancel",
            "Cancel pending/claimed observe request (P5.3)",
            _observe_cancel,
            takes_arg=True,
        ),
        CommandSpec(
            "observe_upload",
            "Request manual thumbnail upload for observe request (P5.4)",
            _observe_upload,
            takes_arg=True,
        ),
        CommandSpec(
            "screenshot_upload",
            "Request manual thumbnail upload for screenshot ID (P5.4)",
            _screenshot_upload,
            takes_arg=True,
        ),
        CommandSpec(
            "upload_status",
            "Show recent upload requests and status (P5.4)",
            _upload_status,
        ),
        CommandSpec(
            "upload_resend",
            "Resend a completed thumbnail upload to chat (P5.4.2)",
            _upload_resend,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "upload_cancel",
            "Cancel pending/claimed upload request (P5.4)",
            _upload_cancel,
            takes_arg=True,
        ),
        CommandSpec(
            "upload_cleanup",
            "Clean up VPS temporary uploaded thumbnails (P5.4)",
            _upload_cleanup,
        ),
        CommandSpec("diagnose", "Hybrid 主机诊断", _diagnose, takes_optional_arg=True),
        CommandSpec("restart", "重启 Conveyor 服务 (需确认)", _restart, takes_arg=True),
        CommandSpec("note", "添加本地笔记 (立即执行, 审计)", _note, takes_arg=True),
        CommandSpec("notes", "搜索/列出本地笔记", _notes, takes_optional_arg=True),
        CommandSpec("remind", "创建本地提醒 (立即执行, 审计)", _remind, takes_arg=True),
        CommandSpec("reminders", "列出本地提醒", _reminders, takes_optional_arg=True),
        CommandSpec("gmail_status", "Gmail 连接状态", _gmail_status),
        CommandSpec("gmail_recent", "最近邮件", _gmail_recent, takes_optional_arg=True),
        CommandSpec("gmail_search", "搜索邮件", _gmail_search, takes_arg=True),
        CommandSpec("gmail_read", "读取邮件", _gmail_read, takes_arg=True),
        CommandSpec("email_send", "发送邮件 (需确认)", _email_send, takes_arg=True),
        # Google OAuth / Calendar / Contacts (P3.4)
        CommandSpec("google_status", "Google OAuth 状态", _google_status),
        CommandSpec("auth_google", "Google OAuth 授权", _auth_google, takes_optional_arg=True),
        CommandSpec("google_revoke", "撤销 Google 授权 (需确认)", _google_revoke),
        CommandSpec("calendar_status", "Calendar 连接状态", _calendar_status),
        CommandSpec("calendar_today", "今日日程", _calendar_today),
        CommandSpec("calendar_tomorrow", "明日日程", _calendar_tomorrow),
        CommandSpec("calendar_week", "本周日程", _calendar_week),
        CommandSpec("calendar_search", "搜索日程", _calendar_search, takes_arg=True),
        CommandSpec("calendar_freebusy", "查询忙闲", _calendar_freebusy, takes_arg=True),
        CommandSpec("calendar_create", "创建日程 (需确认)", _calendar_create, takes_arg=True),
        CommandSpec("contacts_search", "搜索联系人", _contacts_search, takes_arg=True),
        # GitHub (P3.6)
        CommandSpec("github_status", "GitHub 连接状态", _github_status),
        CommandSpec("github_issues", "列出 Issues", _github_issues, takes_optional_arg=True),
        CommandSpec("github_issue", "查看 Issue 详情", _github_issue, takes_arg=True),
        CommandSpec("github_prs", "列出 Pull Requests", _github_prs, takes_optional_arg=True),
        CommandSpec("github_pr", "查看 PR 详情", _github_pr, takes_arg=True),
        CommandSpec("github_ci", "CI 状态", _github_ci, takes_optional_arg=True),
        CommandSpec("github_create_issue", "创建 Issue (审计)", _github_create_issue, takes_arg=True),
        CommandSpec("github_comment", "评论 Issue/PR (需确认)", _github_comment, takes_arg=True),
        # Planner (P3.7)
        CommandSpec("plan_today", "今日优先级分析", _plan_today),
        CommandSpec("plan_dev", "开发计划", _plan_dev),
        CommandSpec("planner_health", "Planner 健康检查", _plan_health),
        CommandSpec("inbox_triage", "邮件分类整理", _plan_triage),
        CommandSpec("schedule_review", "日程审查", _plan_schedule),
        CommandSpec("planners", "列出 Planner Profiles", _planners),
        # Project Profiles (P3.9)
        CommandSpec("projects", "列出项目", _projects),
        CommandSpec("project_add", "添加项目 (审计)", _project_add, takes_arg=True),
        CommandSpec("project_use", "切换活跃项目 (审计)", _project_use, takes_arg=True),
        CommandSpec("project_show", "查看项目详情", _project_show, takes_optional_arg=True),
        CommandSpec("project_remove", "删除项目 (需确认)", _project_remove, takes_arg=True),
        CommandSpec("project_progress", "项目进度、PR 与 CI", _project_progress, takes_optional_arg=True),
        CommandSpec("project_status", "项目状态分析", _project_status, takes_optional_arg=True),
        CommandSpec("project_health", "项目健康检查", _project_health, takes_optional_arg=True),
        CommandSpec("project_roadmap", "项目 Roadmap", _project_roadmap, takes_optional_arg=True),
        CommandSpec("project_next", "项目下一步行动", _project_next, takes_optional_arg=True),
        CommandSpec("project_release_checklist", "发布清单", _project_release_checklist, takes_optional_arg=True),
        CommandSpec("project_brief", "项目简报", _project_brief, takes_optional_arg=True),
        # Setup Wizard (P3.10)
        CommandSpec("setup", "设置向导", _setup),
        CommandSpec("setup_status", "配置状态", _setup_status),
        CommandSpec("setup_check", "设置检查清单", _setup_check),
        CommandSpec("setup_project", "项目配置指南", _setup_project),
        CommandSpec("setup_gmail", "Gmail 配置指南", _setup_gmail),
        CommandSpec("setup_google", "Google 配置指南", _setup_google),
        CommandSpec("setup_github", "GitHub 配置指南", _setup_github),
        # Project Import/Export (P3.11)
        CommandSpec("project_export", "导出项目为 JSON", _project_export, takes_optional_arg=True),
        CommandSpec("project_export_all", "导出所有项目", _project_export_all),
        CommandSpec("project_import", "从 JSON 导入项目", _project_import, takes_arg=True),
        CommandSpec("project_template", "项目模板", _project_template, takes_optional_arg=True),
        # File Search / Knowledge Base (P4.2)
        CommandSpec("files_roots", "列出搜索根目录", _files_roots),
        CommandSpec("files_search", "搜索文件", _files_search, takes_arg=True),
        CommandSpec("files_read", "读取文件", _files_read, takes_arg=True),
        CommandSpec("kb_index", "索引知识库", _kb_index),
        CommandSpec("kb_status", "知识库状态", _kb_status),
        CommandSpec("kb_search", "搜索知识库", _kb_search, takes_arg=True),
        CommandSpec("project_docs", "搜索项目文档", _project_docs, takes_arg=True),
        CommandSpec("kb_collect_facts", "收集本地文档证据", _kb_collect_facts, takes_arg=True),
        # Web Fetch / Search / Research (P4.1)
        CommandSpec("web_fetch", "获取网页内容", _web_fetch, takes_arg=True),
        CommandSpec("web_text", "获取网页文本", _web_text, takes_arg=True),
        CommandSpec("web_headers", "获取 HTTP headers", _web_headers, takes_arg=True),
        CommandSpec("web_search", "Web 搜索", _web_search, takes_arg=True),
        CommandSpec("research", "Web 研究", _research, takes_arg=True),
        CommandSpec("project_research", "项目研究", _project_research, takes_arg=True),
        # Job Queue (P3.8)
        CommandSpec("queue", "查看队列状态", _queue_status),
        CommandSpec("queue_cancel", "取消队列任务", _queue_cancel, takes_arg=True),
        CommandSpec("queue_clear", "取消所有排队中的任务", _queue_clear),
        CommandSpec("queue_pause", "暂停队列", _queue_pause),
        CommandSpec("queue_resume", "恢复队列", _queue_resume),
        # Daily Briefing (P3.5)
        CommandSpec("brief_today", "今日简报", _brief_today),
        CommandSpec("brief_tomorrow", "明日简报", _brief_tomorrow),
        CommandSpec("brief_settings", "简报设置状态", _brief_settings),
        CommandSpec("brief_enable", "启用每日简报", _brief_enable, takes_optional_arg=True),
        CommandSpec("brief_disable", "禁用每日简报 (需确认)", _brief_disable),
        CommandSpec("brief_probe", "简报探针 (dry-run)", _brief_probe),
        CommandSpec("scheduler_status", "提醒调度器状态报告", _scheduler_status),
        CommandSpec("scheduler_probe", "调度器 dry-run 探测", _scheduler_probe),
        CommandSpec("scheduler_probe_live", "调度器实时投递测试 (需确认)", _scheduler_probe_live),
        CommandSpec("audit_tools", "危险工具审计日志", _audit_tools, takes_optional_arg=True),
        CommandSpec("deploy_status", "部署状态", _deploy_status),
        CommandSpec(
            "deploy_verify",
            "P5.2 desktop screenshot observe deploy readiness (read-only)",
            _deploy_verify,
        ),
        CommandSpec("context", "查看最近会话上下文", _context),
        CommandSpec("forget", "清除当前会话记录", _forget),
        CommandSpec("chat_clear", "清空当前会话与对话历史", _forget),
        CommandSpec("watch", "关注话题并定时推送更新", _watch, takes_arg=True),
        CommandSpec("watches", "查看所有关注的话题", _watches),
        CommandSpec("unwatch", "取消话题关注", _unwatch, takes_arg=True),
        CommandSpec(
            "teammate",
            "查看或配置全天候智能体队友状态 (/teammate [check|pause|resume])",
            _teammate,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "sentry",
            "全天候主机与项目哨兵状态",
            _teammate,
            takes_optional_arg=True,
        ),
        CommandSpec(
            "pulse",
            "智能体队友今日早报与晚报小结 (/pulse [morning|evening])",
            _pulse,
            takes_optional_arg=True,
        ),
        CommandSpec("help", "常用操作", _help),
        CommandSpec("commands", "完整命令列表", _commands),
        CommandSpec("nl_help", "自然语言示例", _nl_help),
        # Supervisor goals: answer a `waiting_user` goal from the phone. The
        # owner-only + private-chat gate lives in the handlers (they mutate goal
        # state, and `/goals` is gated too so goal titles stay private).
        CommandSpec("goals", "需要你处理的目标", goal_cmds._goals),
        CommandSpec("goal_reply", "回复等待中的目标", goal_cmds._goal_reply, takes_optional_arg=True),
        CommandSpec("goal_done", "确认目标已达成", goal_cmds._goal_done, takes_optional_arg=True),
        CommandSpec("goal_stop", "停止目标", goal_cmds._goal_stop, takes_optional_arg=True),
    ]
}


_CONVERSATION_CONTROLS = {
    "查看任务进度": "status",
    "看看任务进度": "status",
    "任务进度": "status",
    "查看当前任务": "status",
    "查看帮助": "help",
    "怎么用": "help",
    "使用帮助": "help",
    "清空对话": "chat_clear",
    "清空当前对话": "chat_clear",
    "重新开始对话": "chat_clear",
}


def parse_conversation_control(text: str) -> tuple[str, str] | None:
    """Only whole, explicit control phrases; never match inside a task or quote."""
    normalized = text.strip().rstrip("。.!！?？").strip()
    command = _CONVERSATION_CONTROLS.get(normalized)
    return (command, "") if command else None


def parse_command(text: str) -> tuple[str, str] | None:
    """Strip leading slash, return (name, rest). None if not a command."""
    s = text.strip()
    if not s.startswith("/"):
        return None
    parts = s.split(maxsplit=1)
    name = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    name = name.lstrip("/").lower()
    if not name:
        return None
    return name, rest.strip()


async def run_command(
    cmd_name: str,
    msg: InboundMessage,
    port: OutboundPort,
    runner: CodexRunner,
    settings: Settings,
    arg: str,
) -> bool:
    spec = COMMAND_TABLE.get(cmd_name)
    if not spec:
        return False
    if spec.takes_arg and not arg:
        await port.reply(msg, f"Usage: /{cmd_name} <arg>")
        return True
    await spec.handler(msg, port, runner, settings, arg)
    return True
