"""handlers/commands.py — channel-agnostic command dispatch (003 P1).

Single source of truth for every /<cmd> the bot supports. Each
spec receives an InboundMessage + OutboundPort and produces
zero or more replies. Telegram and Feishu adapters call
`run_command()` after parsing; neither adapter hard-codes a list.

Adapters that don't support a given command simply skip its
entry from their set_my_commands / help text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

from channel.types import InboundMessage, OutboundPort
from conveyor.core.config import Settings
from runner import CodexRunner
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
from handlers.command_groups.host_reports import (
    _maintain,
    _doctor,
    _diag,
    _security,
    _ratelimit,
    _audit,
    _log,
    _meta,
    _metrics,
    _health_summary,
    _health,
    _smoke,
    _editcheck,
)
from handlers.command_groups.host_tools import (
    _diagnose,
    _restart,
    _audit_tools,
    _deploy_status,
    _deploy_verify,
    _tool_disk,
    _tool_logs,
    _tool_service_status,
    _tool_git_status,
)
from handlers.command_groups.job_control import (
    DATE_ARG_PATTERN,
    _status,
    _last,
    _cancel,
    _diff,
    _discard,
    _apply,
    _jobs,
    _clean,
    _memory,
    _journal,
    _context,
    _forget,
    _queue_status,
    _queue_cancel,
    _queue_clear,
    _queue_pause,
    _queue_resume,
)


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
