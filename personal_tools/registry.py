"""personal_tools/registry.py — personal tool registry and execution."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from conveyor.core.config import Settings
from conveyor.core.danger_level import DangerLevel
from personal_tools.base import PersonalToolSpec, ToolResult
from conveyor.automation import overnight_chat
from personal_tools import notes as notes_tools
from personal_tools import reminders as reminders_tools
from personal_tools import gmail_imap as gmail_tools
from personal_tools import email_smtp as email_tools
from personal_tools import google_oauth as oauth_tools
from personal_tools import calendar_google as calendar_tools
from personal_tools import contacts_google as contacts_tools
from personal_tools import briefing as briefing_tools
from personal_tools import github_tools as github_tools
from personal_tools import planner as planner_tools
from personal_tools import projects as projects_tools
from personal_tools.project_progress import project_progress
from personal_tools import setup as setup_tools
from personal_tools import project_io as project_io_tools
from personal_tools import web_fetch as web_fetch_tools
from personal_tools import browser_read as browser_read_tools
from personal_tools import browser_interact as browser_interact_tools
from personal_tools import browser_submit as browser_submit_tools
from personal_tools import browser_login as browser_login_tools
from personal_tools import web_search as web_search_tools
from personal_tools import research as research_tools
from personal_tools import file_search as file_search_tools
from personal_tools import kb as kb_tools
from personal_tools import queue_tools as queue_tools
from personal_tools import routines as routines_tools
from personal_tools import hooks as hook_tools
from personal_tools import long_term_memory as memory_tools
from personal_tools import skills as skills_tools
from personal_tools import sentry as sentry_tools

PersonalExecutor = Callable[..., Awaitable[ToolResult]]

PERSONAL_TOOL_REGISTRY: dict[str, PersonalToolSpec] = {}
_PERSONAL_EXECUTORS: dict[str, PersonalExecutor] = {}
_BLOCKING_TOOLS: set[str] = set()


def _register(
    name: str,
    summary: str,
    danger: DangerLevel,
    executor: PersonalExecutor,
    *,
    keywords: tuple[str, ...] = (),
    blocking: bool = False,
) -> None:
    PERSONAL_TOOL_REGISTRY[name] = PersonalToolSpec(
        name=name,
        summary=summary,
        danger=danger,
        keywords=keywords,
    )
    _PERSONAL_EXECUTORS[name] = executor
    if blocking:
        _BLOCKING_TOOLS.add(name)


def register_personal_tools() -> None:
    if PERSONAL_TOOL_REGISTRY:
        return
    _register(
        "notes.add",
        "添加本地笔记",
        DangerLevel.WRITE_SAFE,
        notes_tools.notes_add,
        keywords=("笔记", "note"),
    )
    _register(
        "notes.search",
        "搜索本地笔记",
        DangerLevel.READ,
        notes_tools.notes_search,
    )
    _register(
        "notes.list_recent",
        "列出最近笔记",
        DangerLevel.READ,
        notes_tools.notes_list_recent,
    )
    _register(
        "notes.delete",
        "删除本地笔记 (需确认)",
        DangerLevel.DESTRUCTIVE,
        notes_tools.notes_delete,
    )
    _register(
        "reminders.create",
        "创建本地提醒",
        DangerLevel.WRITE_SAFE,
        reminders_tools.reminders_create,
        keywords=("提醒", "remind"),
    )
    _register(
        "reminders.list",
        "列出提醒",
        DangerLevel.READ,
        reminders_tools.reminders_list,
    )
    _register(
        "reminders.cancel",
        "取消提醒 (需确认)",
        DangerLevel.WRITE,
        reminders_tools.reminders_cancel,
    )
    _register(
        "reminders.due",
        "列出到期提醒",
        DangerLevel.READ,
        reminders_tools.reminders_due,
    )
    # Gmail tools (P3.3)
    _register(
        "gmail.status",
        "Gmail 连接状态",
        DangerLevel.READ,
        gmail_tools.gmail_status_adapter,
        keywords=("gmail", "邮箱状态"),
        blocking=True,
    )
    _register(
        "gmail.recent",
        "最近邮件",
        DangerLevel.READ,
        gmail_tools.gmail_recent_adapter,
        keywords=("邮件", "email"),
        blocking=True,
    )
    _register(
        "gmail.search",
        "搜索邮件",
        DangerLevel.READ,
        gmail_tools.gmail_search_adapter,
        keywords=("搜索邮件",),
        blocking=True,
    )
    _register(
        "gmail.read",
        "读取邮件",
        DangerLevel.READ,
        gmail_tools.gmail_read_adapter,
        keywords=("读取邮件",),
        blocking=True,
    )
    _register(
        "email.send",
        "发送邮件 (需确认) (<收件人> | <主题> | <正文>)",
        DangerLevel.WRITE,
        email_tools.email_send_adapter,
        keywords=("发邮件", "send email"),
        blocking=True,
    )
    # Google OAuth (P3.4)
    _register(
        "google.status",
        "Google OAuth 状态",
        DangerLevel.READ,
        oauth_tools.google_status_adapter,
        keywords=("google", "oauth"),
        blocking=True,
    )
    _register(
        "google.auth",
        "Google OAuth 授权",
        DangerLevel.WRITE,
        oauth_tools.google_auth_adapter,
        keywords=("授权", "auth"),
        blocking=True,
    )
    _register(
        "google.revoke",
        "撤销 Google 授权 (需确认)",
        DangerLevel.DESTRUCTIVE,
        oauth_tools.google_revoke_adapter,
        keywords=("撤销授权",),
        blocking=True,
    )
    # Google Calendar (P3.4)
    _register(
        "calendar.status",
        "Calendar 连接状态",
        DangerLevel.READ,
        calendar_tools.calendar_status_adapter,
        keywords=("日历", "calendar"),
        blocking=True,
    )
    _register(
        "calendar.today",
        "今日日程",
        DangerLevel.READ,
        calendar_tools.calendar_today_adapter,
        keywords=("今天", "today"),
        blocking=True,
    )
    _register(
        "calendar.tomorrow",
        "明日日程",
        DangerLevel.READ,
        calendar_tools.calendar_tomorrow_adapter,
        keywords=("明天", "tomorrow"),
        blocking=True,
    )
    _register(
        "calendar.week",
        "本周日程",
        DangerLevel.READ,
        calendar_tools.calendar_week_adapter,
        keywords=("本周", "week"),
        blocking=True,
    )
    _register(
        "calendar.search",
        "搜索日程",
        DangerLevel.READ,
        calendar_tools.calendar_search_adapter,
        keywords=("搜索日程",),
        blocking=True,
    )
    _register(
        "calendar.freebusy",
        "查询忙闲",
        DangerLevel.READ,
        calendar_tools.calendar_freebusy_adapter,
        keywords=("忙闲", "freebusy"),
        blocking=True,
    )
    _register(
        "calendar.create",
        "创建日程 (需确认)",
        DangerLevel.WRITE,
        calendar_tools.calendar_create_adapter,
        keywords=("创建日程", "新建日程"),
        blocking=True,
    )
    # Google Contacts (P3.4)
    _register(
        "contacts.search",
        "搜索联系人",
        DangerLevel.READ,
        contacts_tools.contacts_search_adapter,
        keywords=("联系人", "contacts"),
        blocking=True,
    )
    # Daily Briefing (P3.5)
    _register(
        "briefing.status",
        "Briefing 设置状态",
        DangerLevel.READ,
        briefing_tools.briefing_status_adapter,
        keywords=("briefing", "简报"),
        blocking=True,
    )
    _register(
        "briefing.today",
        "今日简报",
        DangerLevel.READ,
        briefing_tools.briefing_today_adapter,
        keywords=("今日简报",),
        blocking=True,
    )
    _register(
        "briefing.tomorrow",
        "明日简报",
        DangerLevel.READ,
        briefing_tools.briefing_tomorrow_adapter,
        keywords=("明日简报",),
        blocking=True,
    )
    _register(
        "briefing.enable",
        "启用 Briefing (立即执行)",
        DangerLevel.WRITE_SAFE,
        briefing_tools.briefing_enable_adapter,
        keywords=("启用简报",),
        blocking=True,
    )
    _register(
        "briefing.disable",
        "禁用 Briefing (需确认)",
        DangerLevel.WRITE,
        briefing_tools.briefing_disable_adapter,
        keywords=("禁用简报",),
        blocking=True,
    )
    _register(
        "briefing.probe",
        "Briefing 探针 (dry-run)",
        DangerLevel.READ,
        briefing_tools.briefing_probe_adapter,
        keywords=("简报探针",),
        blocking=True,
    )
    # GitHub tools (P3.6)
    _register(
        "github.status",
        "GitHub 连接状态",
        DangerLevel.READ,
        github_tools.github_status_adapter,
        keywords=("github",),
        blocking=True,
    )
    _register(
        "github.issues",
        "列出 Issues",
        DangerLevel.READ,
        github_tools.github_issues_adapter,
        keywords=("issue",),
        blocking=True,
    )
    _register(
        "github.issue",
        "查看 Issue 详情",
        DangerLevel.READ,
        github_tools.github_issue_adapter,
        blocking=True,
    )
    _register(
        "github.prs",
        "列出 Pull Requests",
        DangerLevel.READ,
        github_tools.github_prs_adapter,
        keywords=("pr", "pull request"),
        blocking=True,
    )
    _register(
        "github.pr",
        "查看 PR 详情",
        DangerLevel.READ,
        github_tools.github_pr_adapter,
        blocking=True,
    )
    _register(
        "github.ci",
        "CI 状态",
        DangerLevel.READ,
        github_tools.github_ci_adapter,
        keywords=("ci", "构建"),
        blocking=True,
    )
    _register(
        "github.create_issue",
        "创建 Issue (审计) (<标题> | <正文>)",
        DangerLevel.WRITE_SAFE,
        github_tools.github_create_issue_adapter,
        keywords=("创建 issue",),
        blocking=True,
    )
    _register(
        "github.comment",
        "评论 Issue/PR (需确认) (<编号> | <正文>)",
        DangerLevel.WRITE,
        github_tools.github_comment_adapter,
        keywords=("评论",),
        blocking=True,
    )
    # Planner profiles (P3.7)
    _register(
        "planner.list",
        "列出 Planner Profiles",
        DangerLevel.READ,
        planner_tools.planner_status_adapter,
        keywords=("planner", "计划"),
    )
    _register(
        "planner.today",
        "今日优先级分析",
        DangerLevel.READ,
        planner_tools.planner_today_adapter,
        keywords=("优先", "今天干啥"),
    )
    _register(
        "planner.dev",
        "开发计划",
        DangerLevel.READ,
        planner_tools.planner_dev_adapter,
        keywords=("开发计划",),
    )
    _register(
        "planner.health",
        "项目健康检查",
        DangerLevel.READ,
        planner_tools.planner_health_adapter,
        keywords=("项目健康",),
    )
    _register(
        "planner.triage",
        "邮件分类整理",
        DangerLevel.READ,
        planner_tools.planner_triage_adapter,
        keywords=("整理邮件",),
    )
    _register(
        "planner.schedule",
        "日程审查",
        DangerLevel.READ,
        planner_tools.planner_schedule_adapter,
        keywords=("日程安排",),
    )
    _register("project.progress", "查询 GitHub 项目进度、PR 和 CI", DangerLevel.READ,
              project_progress, keywords=("项目进度", "项目进展"))
    _register('nightly.start','启动有时限的预览夜间任务',DangerLevel.WRITE_SAFE,overnight_chat.start)
    _register('nightly.status','查看夜间任务',DangerLevel.READ,overnight_chat.status)
    _register('nightly.cancel','停止夜间任务',DangerLevel.WRITE_SAFE,overnight_chat.cancel)
    # Project Profiles (P3.9)
    _register(
        "projects.list",
        "列出项目",
        DangerLevel.READ,
        projects_tools.projects_list_adapter,
        keywords=("项目", "project"),
    )
    _register(
        "projects.add",
        "添加项目",
        DangerLevel.WRITE_SAFE,
        projects_tools.projects_add_adapter,
        keywords=("添加项目",),
    )
    _register(
        "projects.use",
        "切换活跃项目",
        DangerLevel.WRITE_SAFE,
        projects_tools.projects_use_adapter,
        keywords=("切换项目",),
    )
    _register(
        "projects.show",
        "查看项目详情",
        DangerLevel.READ,
        projects_tools.projects_show_adapter,
        keywords=("项目详情",),
    )
    _register(
        "projects.remove",
        "删除项目 (需确认)",
        DangerLevel.DESTRUCTIVE,
        projects_tools.projects_remove_adapter,
        keywords=("删除项目",),
    )
    _register(
        "project.status",
        "项目状态分析",
        DangerLevel.READ,
        projects_tools.project_status_adapter,
        keywords=("项目状态",),
    )
    _register(
        "project.health",
        "项目健康检查",
        DangerLevel.READ,
        projects_tools.project_health_adapter,
        keywords=("项目健康",),
    )
    _register(
        "project.roadmap",
        "项目 Roadmap",
        DangerLevel.READ,
        projects_tools.project_roadmap_adapter,
        keywords=("roadmap", "路线图"),
    )
    _register(
        "project.next",
        "项目下一步行动",
        DangerLevel.READ,
        projects_tools.project_next_adapter,
        keywords=("下一步",),
    )
    _register(
        "project.release_checklist",
        "项目发布清单",
        DangerLevel.READ,
        projects_tools.project_release_checklist_adapter,
        keywords=("发布清单", "release"),
    )
    _register(
        "project.brief",
        "项目简报",
        DangerLevel.READ,
        projects_tools.project_brief_adapter,
        keywords=("项目简报",),
    )
    # Setup Wizard (P3.10)
    _register(
        "setup.status",
        "配置状态概览",
        DangerLevel.READ,
        setup_tools.setup_status_adapter,
        keywords=("setup", "配置"),
        blocking=True,
    )
    _register(
        "setup.check",
        "设置检查清单",
        DangerLevel.READ,
        setup_tools.setup_check_adapter,
        keywords=("检查",),
        blocking=True,
    )
    _register(
        "setup.project",
        "项目配置指南",
        DangerLevel.READ,
        setup_tools.setup_project_adapter,
        keywords=("项目配置",),
        blocking=True,
    )
    _register(
        "setup.gmail",
        "Gmail 配置指南",
        DangerLevel.READ,
        setup_tools.setup_gmail_adapter,
        keywords=("gmail配置",),
        blocking=True,
    )
    _register(
        "setup.google",
        "Google OAuth 配置指南",
        DangerLevel.READ,
        setup_tools.setup_google_adapter,
        keywords=("google配置",),
        blocking=True,
    )
    _register(
        "setup.github",
        "GitHub 配置指南",
        DangerLevel.READ,
        setup_tools.setup_github_adapter,
        keywords=("github配置",),
        blocking=True,
    )
    # Project Import/Export (P3.11)
    _register(
        "project.export",
        "导出项目为 JSON",
        DangerLevel.READ,
        project_io_tools.project_export_adapter,
        keywords=("导出项目",),
    )
    _register(
        "project.export_all",
        "导出所有项目",
        DangerLevel.READ,
        project_io_tools.project_export_all_adapter,
        keywords=("导出所有",),
    )
    _register(
        "project.import",
        "从 JSON 导入项目",
        DangerLevel.WRITE_SAFE,
        project_io_tools.project_import_adapter,
        keywords=("导入项目",),
    )
    _register(
        "project.template",
        "项目模板",
        DangerLevel.READ,
        project_io_tools.project_template_adapter,
        keywords=("项目模板",),
    )
    # G1 external browser: intentionally separate from the legacy curl fetch tools.
    _register(
        "browser.read_webpage",
        "Read one exact HTTPS URL as UNTRUSTED text; operator approval required first",
        DangerLevel.READ,
        browser_read_tools.read_webpage_adapter,
    )
    _register(
        "browser.browse_site",
        "G2 typed approved-site browsing: JSON {url,actions}; operator approval required",
        DangerLevel.READ,
        browser_interact_tools.browse_site_adapter,
    )
    _register(
        "browser.prepare_submit",
        "G3 prepare a non-sensitive form preview for human approval",
        DangerLevel.READ,
        browser_submit_tools.prepare,
    )
    # G4 opt-in: credentials are loaded only inside the server executor.
    _register(
        "browser.login",
        "Log in to a preconfigured exact domain; arg is only the domain, never credentials",
        DangerLevel.READ,
        browser_login_tools.login_adapter,
    )
    # Web Fetch (P4.1 Phase A)
    _register(
        "web.fetch",
        "获取网页内容",
        DangerLevel.READ,
        web_fetch_tools.web_fetch_adapter,
        keywords=("网页", "fetch"),
        blocking=True,
    )
    _register(
        "web.text",
        "获取网页文本",
        DangerLevel.READ,
        web_fetch_tools.web_text_adapter,
        keywords=("网页文本",),
        blocking=True,
    )
    _register(
        "web.headers",
        "获取 HTTP headers",
        DangerLevel.READ,
        web_fetch_tools.web_headers_adapter,
        keywords=("headers",),
        blocking=True,
    )
    # Web Search (P4.1 Phase B)
    _register(
        "web.search",
        "Web 搜索",
        DangerLevel.READ,
        web_search_tools.web_search_adapter,
        keywords=("搜索", "search"),
        blocking=True,
    )
    # Research (P4.1 Phase C)
    _register(
        "research.run",
        "Web 研究",
        DangerLevel.READ,
        research_tools.research_adapter,
        keywords=("研究", "research"),
        blocking=True,
    )
    _register(
        "research.project",
        "项目相关研究",
        DangerLevel.READ,
        research_tools.project_research_adapter,
        keywords=("项目研究",),
        blocking=True,
    )
    # File Search (P4.2)
    _register(
        "files.list_roots",
        "列出搜索根目录",
        DangerLevel.READ,
        file_search_tools.files_list_roots_adapter,
        keywords=("搜索根目录", "文件根目录"),
        blocking=True,
    )
    _register(
        "files.search",
        "搜索文件",
        DangerLevel.READ,
        file_search_tools.files_search_adapter,
        keywords=("搜索文件", "文件搜索"),
        blocking=True,
    )
    _register(
        "files.read",
        "读取文件",
        DangerLevel.READ,
        file_search_tools.files_read_adapter,
        keywords=("读取文件",),
        blocking=True,
    )
    # Knowledge Base (P4.2)
    _register(
        "kb.index",
        "索引知识库",
        DangerLevel.WRITE_SAFE,
        kb_tools.kb_index_adapter,
        keywords=("索引", "index"),
        blocking=True,
    )
    _register(
        "kb.status",
        "知识库状态",
        DangerLevel.READ,
        kb_tools.kb_status_adapter,
        keywords=("知识库状态",),
        blocking=True,
    )
    _register(
        "kb.search",
        "搜索知识库",
        DangerLevel.READ,
        kb_tools.kb_search_adapter,
        keywords=("知识库搜索", "搜索知识库"),
        blocking=True,
    )
    _register(
        "kb.collect_facts",
        "收集本地文档证据",
        DangerLevel.READ,
        kb_tools.kb_collect_facts_adapter,
        keywords=("收集证据", "文档证据", "事实收集"),
        blocking=True,
    )
    # Queue status (P4.3.1)
    _register(
        "queue.status",
        "查看任务队列状态",
        DangerLevel.READ,
        queue_tools.queue_status_adapter,
        keywords=("队列", "queue"),
    )
    # General Routines (P1-4)
    _register(
        "routine.list",
        "列出定时任务",
        DangerLevel.READ,
        routines_tools.routine_list,
        keywords=("定时任务", "routine"),
    )
    _register(
        "routine.create",
        "创建定时任务 (<5-field cron> | <prompt> [| <name>])",
        DangerLevel.WRITE,
        routines_tools.routine_create,
        keywords=("创建定时任务", "新建routine"),
    )
    _register(
        "routine.pause",
        "暂停定时任务 (<id>)",
        DangerLevel.WRITE_SAFE,
        routines_tools.routine_pause,
        keywords=("暂停定时任务",),
    )
    _register(
        "routine.resume",
        "恢复定时任务 (<id>)",
        DangerLevel.WRITE_SAFE,
        routines_tools.routine_resume,
        keywords=("恢复定时任务",),
    )
    _register(
        "routine.delete",
        "删除定时任务 (<id>)",
        DangerLevel.WRITE,
        routines_tools.routine_delete,
        keywords=("删除定时任务",),
    )
    _register(
        "routine.run",
        "立即运行定时任务 (<id>)",
        DangerLevel.WRITE,
        routines_tools.routine_run,
        keywords=("运行定时任务", "跑routine"),
    )

    _register("hook.list", "List webhook triggers without secrets", DangerLevel.READ, hook_tools.hook_list,
              keywords=("list hooks", "webhooks"))
    _register("hook.manage", "Manage hooks: add <routine_id> [github] [| JSON filter], rotate|pause|resume|delete <hook_id>",
              DangerLevel.WRITE, hook_tools.hook_manage, keywords=("hook add", "hook rotate", "hook pause", "hook delete"))

    # Durable long-term memory (flagged off in is_exposed / chat_tools).
    _register(
        "memory.remember",
        "记住一句话事实（跨会话；需确认；不存密钥）",
        DangerLevel.WRITE,
        memory_tools.memory_remember,
        keywords=("记住", "remember"),
    )
    _register(
        "memory.forget",
        "删除一条长期记忆（<#id 或原句>；需确认；真正删除）",
        DangerLevel.WRITE,
        memory_tools.memory_forget,
        keywords=("忘掉", "忘记", "forget"),
    )
    _register(
        "memory.list",
        "列出长期记忆（档案 + 日志）",
        DangerLevel.READ,
        memory_tools.memory_list,
        keywords=("记忆列表",),
    )
    _register(
        "memory.search",
        "搜索长期记忆",
        DangerLevel.READ,
        memory_tools.memory_search,
        keywords=("搜索记忆",),
    )
    # Hermes-style agent notes (flag CONVEYOR_AGENT_NOTES; see agent_memory.py).
    # WRITE_SAFE, and the chat tool loop runs it without approval: notes are
    # only ever injected as untrusted data and the owner can edit them.
    from conveyor.agents import agent_memory
    _register(
        "memory.note",
        "代理自己的简短笔记：环境与主人项目（JSON {action: add|replace|remove, text, id?}；不存密钥）",
        DangerLevel.WRITE_SAFE,
        agent_memory.memory_note,
    )
    _register(
        "session.search",
        "搜索过去的对话记录",
        DangerLevel.READ,
        memory_tools.session_search,
        keywords=("搜索对话", "历史对话", "过去对话"),
    )

    # Reusable skills library (flagged off in is_exposed / chat_tools).
    _register(
        "skill.list",
        "列出可用技能 (slug 和描述)",
        DangerLevel.READ,
        skills_tools.skill_list,
        keywords=("技能", "skill"),
    )
    _register(
        "skill.load",
        "加载技能操作说明 (<slug>)",
        DangerLevel.READ,
        skills_tools.skill_load,
        keywords=("加载技能", "load skill"),
    )
    _register(
        "skill.create",
        "创建技能 (需确认) (<名称> | <描述> | <正文>)",
        DangerLevel.WRITE,
        skills_tools.skill_create,
        keywords=("创建技能", "新建技能"),
    )
    # --- Always-On Teammate & Sentry ---
    _register(
        "teammate",
        "全天候智能体队友综合控制 (/teammate [check|pause|resume|mute])",
        DangerLevel.WRITE_SAFE,
        sentry_tools.teammate_run_tool,
        keywords=("队友", "teammate", "哨兵", "sentry"),
    )
    _register(
        "teammate.status",
        "查看全天候智能体队友状态与配置",
        DangerLevel.READ,
        sentry_tools.teammate_status_tool,
        keywords=("队友状态", "哨兵状态", "巡检状态"),
    )
    _register(
        "teammate.check",
        "立即执行全系统与项目健康巡检",
        DangerLevel.READ,
        sentry_tools.teammate_check_tool,
        keywords=("系统巡检", "立刻巡检", "排查", "体检", "patrol"),
    )
    _register(
        "teammate.pause",
        "暂停全天候队友的主动预警推送",
        DangerLevel.WRITE_SAFE,
        sentry_tools.teammate_pause_tool,
        keywords=("暂停巡检", "暂停预警", "暂停提醒"),
    )
    _register(
        "teammate.resume",
        "恢复全天候队友的主动巡检与预警推送",
        DangerLevel.WRITE_SAFE,
        sentry_tools.teammate_resume_tool,
        keywords=("恢复巡检", "恢复预警", "恢复提醒"),
    )
    _register(
        "teammate.pulse",
        "智能体队友晨会早报与晚间总结 (/teammate pulse [morning|evening])",
        DangerLevel.READ,
        sentry_tools.teammate_pulse_tool,
        keywords=("今日早报", "今日晚报", "队友简报", "每日脉搏", "pulse"),
    )


def get_personal_tool(name: str) -> PersonalToolSpec | None:
    register_personal_tools()
    if name == "browser.login" and not browser_login_tools.enabled():
        return None
    return PERSONAL_TOOL_REGISTRY.get(name)


def requires_personal_confirmation(name: str) -> bool:
    spec = get_personal_tool(name)
    if spec is None:
        return False
    return spec.danger in (DangerLevel.WRITE, DangerLevel.DESTRUCTIVE)


def _consume_task_exception(task: asyncio.Task[ToolResult]) -> None:
    if not task.cancelled():
        task.exception()


async def _await_and_audit(
    task: asyncio.Task[ToolResult],
    settings: Settings,
    spec: PersonalToolSpec,
    tool_name: str,
    arg: str,
    *,
    operator_id: str,
    channel: str,
    chat_id: str,
) -> None:
    # A write already started in the worker thread cannot be stopped mid-call,
    # so wait for it and record the outcome before letting cancellation exit.
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if task.cancelled():
        return
    from conveyor.core.tool_audit import audit_tool_event

    exc = task.exception()
    if exc is not None:
        audit_tool_event(
            settings,
            operator_id=operator_id,
            chat_id=chat_id,
            channel=channel,
            tool_name=tool_name,
            arg=arg,
            danger=spec.danger.value,
            action="executed",
            error_preview=str(exc),
        )
        return
    audit_tool_event(
        settings,
        operator_id=operator_id,
        chat_id=chat_id,
        channel=channel,
        tool_name=tool_name,
        arg=arg,
        danger=spec.danger.value,
        action="executed",
        result_preview=task.result().text,
    )


async def execute_personal_tool(
    settings: Settings,
    tool_name: str,
    arg: str,
    *,
    operator_id: str,
    channel: str = "",
    chat_id: str = "",
) -> str:
    from conveyor.core.action_result import ActionResult
    register_personal_tools()
    spec = get_personal_tool(tool_name)
    if spec is None:
        return ActionResult(f"未知个人工具: {tool_name}", ok=False)
    executor = _PERSONAL_EXECUTORS.get(tool_name)
    if executor is None:
        return ActionResult(f"未知个人工具: {tool_name}", ok=False)
    try:
        if tool_name in _BLOCKING_TOOLS:
            task = asyncio.create_task(
                asyncio.to_thread(
                    lambda: asyncio.run(
                        executor(
                            settings, arg,
                            operator_id=operator_id,
                            channel=channel,
                            chat_id=chat_id,
                        )
                    )
                )
            )
            try:
                result: ToolResult = await asyncio.shield(task)
            except asyncio.CancelledError:
                if spec.danger != DangerLevel.READ:
                    await _await_and_audit(
                        task, settings, spec, tool_name, arg,
                        operator_id=operator_id, channel=channel, chat_id=chat_id,
                    )
                else:
                    task.add_done_callback(_consume_task_exception)
                raise
        else:
            result = await executor(
                settings, arg,
                operator_id=operator_id,
                channel=channel,
                chat_id=chat_id,
            )
    except Exception as exc:
        return ActionResult(f"个人工具 {tool_name} 执行失败: {type(exc).__name__}", ok=False)
    return ActionResult(result.text, ok=result.ok)


def personal_tool_danger(name: str) -> str:
    spec = get_personal_tool(name)
    return spec.danger.value if spec else "unknown"


register_personal_tools()
