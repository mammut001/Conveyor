"""Tool labels and /tools, /help, /commands, /nl_help handlers."""
from __future__ import annotations

from conveyor.core.tool_registry import TOOL_REGISTRY, DangerLevel

# Slash aliases shown in /tools (tool name -> slash commands).
_TOOL_SLASH: dict[str, tuple[str, ...]] = {
    "load": ("/load", "/vps"),
    "ps": ("/ps",),
    "htop": ("/htop",),
    "disk": ("/disk",),
    "logs": ("/logs",),
    "service_status": ("/service_status",),
    "git_status": ("/git_status",),
    "service_restart": ("/restart telegram|feishu|maintain",),
    "scheduler_status": ("/scheduler_status",),
    "scheduler_probe": ("/scheduler_probe",),
    "scheduler_probe_live": ("/scheduler_probe_live",),
    "gmail.status": ("/gmail_status",),
    "gmail.recent": ("/gmail_recent",),
    "gmail.search": ("/gmail_search",),
    "gmail.read": ("/gmail_read",),
    "email.send": ("/email_send",),
    "google.status": ("/google_status",),
    "google.auth": ("/auth_google",),
    "google.revoke": ("/google_revoke",),
    "calendar.status": ("/calendar_status",),
    "calendar.today": ("/calendar_today",),
    "calendar.tomorrow": ("/calendar_tomorrow",),
    "calendar.week": ("/calendar_week",),
    "calendar.search": ("/calendar_search",),
    "calendar.freebusy": ("/calendar_freebusy",),
    "calendar.create": ("/calendar_create",),
    "contacts.search": ("/contacts_search",),
    "briefing.status": ("/brief_settings",),
    "briefing.today": ("/brief_today",),
    "briefing.tomorrow": ("/brief_tomorrow",),
    "briefing.enable": ("/brief_enable",),
    "briefing.disable": ("/brief_disable",),
    "briefing.probe": ("/brief_probe",),
    "github.status": ("/github_status",),
    "github.issues": ("/github_issues",),
    "github.issue": ("/github_issue",),
    "github.prs": ("/github_prs",),
    "github.pr": ("/github_pr",),
    "github.ci": ("/github_ci",),
    "github.create_issue": ("/github_create_issue",),
    "github.comment": ("/github_comment",),
    "planner.list": ("/planners",),
    "planner.today": ("/plan_today",),
    "planner.dev": ("/plan_dev",),
    "planner.health": ("/planner_health",),
    "planner.triage": ("/inbox_triage",),
    "planner.schedule": ("/schedule_review",),
    "projects.list": ("/projects",),
    "projects.add": ("/project_add",),
    "projects.use": ("/project_use",),
    "projects.show": ("/project_show",),
    "projects.remove": ("/project_remove",),
    "project.progress": ("/project_progress",),
    "project.status": ("/project_status",),
    "project.health": ("/project_health",),
    "project.roadmap": ("/project_roadmap",),
    "project.next": ("/project_next",),
    "project.release_checklist": ("/project_release_checklist",),
    "project.brief": ("/project_brief",),
    "setup.status": ("/setup", "/setup_status"),
    "setup.check": ("/setup_check",),
    "setup.project": ("/setup_project",),
    "setup.gmail": ("/setup_gmail",),
    "setup.google": ("/setup_google",),
    "setup.github": ("/setup_github",),
    "project.export": ("/project_export",),
    "project.export_all": ("/project_export_all",),
    "project.import": ("/project_import",),
    "project.template": ("/project_template",),
    # Web / Research (P4.1)
    "web.fetch": ("/web_fetch",),
    "web.text": ("/web_text",),
    "web.headers": ("/web_headers",),
    "web.search": ("/web_search",),
    "research.run": ("/research",),
    "research.project": ("/project_research",),
    # File Search / Knowledge Base (P4.2)
    "files.list_roots": ("/files_roots",),
    "files.search": ("/files_search",),
    "files.read": ("/files_read",),
    "kb.index": ("/kb_index",),
    "kb.status": ("/kb_status",),
    "kb.search": ("/kb_search",),
    "kb.collect_facts": ("/kb_collect_facts",),
    # Execution nodes (P5.0)
    "nodes.status": ("/nodes", "/node_status"),
    "computer.status": ("/computer_status",),
    "computer.task": ("/computer_task",),
    "computer.retry": ("/computer_retry", "/computer_resume"),
    "computer.stop": ("/computer_stop",),
    "computer.observe": ("/computer_screenshot", "/computer_observe"),
    "computer.action": ("/computer_action",),
    "desktop.screenshot.status": ("/desktop_screenshot_status", "/screenshot_status"),
    "desktop.observe.request": ("/observe_request", "/screenshot_request", "/request_screenshot", "/observe_preview", "/screenshot_preview"),
    "desktop.observe.status": ("/observe_status",),
    "desktop.observe.cancel": ("/observe_cancel",),
    "desktop.upload.request": ("/observe_upload", "/screenshot_upload"),
    "desktop.upload.status": ("/upload_status",),
    "desktop.upload.resend": ("/upload_resend",),
    "desktop.upload.cancel": ("/upload_cancel",),
    "desktop.upload.cleanup": ("/upload_cleanup",),
    # Always-On Teammate & Sentry
    "teammate": ("/teammate",),
    "teammate.status": ("/teammate", "/sentry"),
    "teammate.check": ("/teammate check", "/sentry check"),
    "teammate.pause": ("/teammate pause",),
    "teammate.resume": ("/teammate resume",),
    "teammate.pulse": ("/pulse", "/teammate pulse"),
}

_TOOL_EXAMPLES: dict[str, str] = {
    "load": "看看负载",
    "disk": "磁盘空间",
    "logs": "看日志",
    "service_status": "服务还在跑吗",
    "git_status": "git status",
    "service_restart": "重启 telegram bot",
    "scheduler_status": "调度器状态",
    "scheduler_probe": "探测调度器",
    "scheduler_probe_live": "实时测试投递",
    "gmail.status": "邮箱状态",
    "gmail.recent": "最近邮件",
    "gmail.search": "搜索邮件",
    "gmail.read": "读取邮件",
    "email.send": "发邮件",
    "google.status": "google 状态",
    "google.auth": "授权 google",
    "calendar.status": "日历状态",
    "calendar.today": "今天的日程",
    "calendar.tomorrow": "明天的日程",
    "calendar.week": "本周日程",
    "calendar.search": "搜索日程",
    "calendar.freebusy": "查询忙闲",
    "calendar.create": "创建日程",
    "contacts.search": "搜索联系人",
    "briefing.status": "简报设置",
    "briefing.today": "今日简报",
    "briefing.tomorrow": "明日简报",
    "briefing.enable": "启用简报",
    "briefing.disable": "禁用简报",
    "briefing.probe": "简报探针",
    "github.status": "github 状态",
    "github.issues": "看看 issue",
    "github.issue": "查看 issue",
    "github.prs": "看看 PR",
    "github.pr": "查看 PR",
    "github.ci": "CI 状态",
    "github.create_issue": "创建 issue",
    "github.comment": "评论",
    "planner.list": "看看 planner",
    "planner.today": "今天应该先干啥",
    "planner.dev": "今天开发计划",
    "planner.health": "项目健康状态",
    "planner.triage": "帮我整理邮件",
    "planner.schedule": "今天日程安排",
    "projects.list": "项目列表",
    "projects.add": "添加项目",
    "projects.use": "切换项目",
    "projects.show": "项目详情",
    "projects.remove": "删除项目",
    "project.status": "项目状态",
    "project.health": "项目健康",
    "project.roadmap": "项目 roadmap",
    "project.next": "项目下一步",
    "project.release_checklist": "发布清单",
    "project.brief": "项目简报",
    "setup.status": "配置状态",
    "setup.check": "检查清单",
    "setup.project": "项目配置",
    "setup.gmail": "gmail 配置",
    "setup.google": "google 配置",
    "setup.github": "github 配置",
    "project.export": "导出项目",
    "project.export_all": "导出所有项目",
    "project.import": "导入项目",
    "project.template": "项目模板",
    # Web / Research (P4.1)
    "web.fetch": "获取网页",
    "web.text": "网页文本",
    "web.headers": "HTTP headers",
    "web.search": "搜索",
    "research.run": "研究",
    "research.project": "项目研究",
    # File Search / Knowledge Base (P4.2)
    "files.list_roots": "搜索根目录",
    "files.search": "搜索文件",
    "files.read": "读取文件",
    "kb.index": "索引知识库",
    "kb.status": "知识库状态",
    "kb.search": "知识库搜索",
    "kb.collect_facts": "收集文档证据",
    # Execution nodes (P5.0)
    "nodes.status": "节点状态",
    "computer.status": "Computer Use 状态",
    "computer.task": "操作电脑完成任务",
    "computer.retry": "重试或恢复电脑任务",
    "computer.stop": "停止电脑任务",
    "computer.observe": "电脑截图观察",
    "computer.action": "执行单个桌面动作",
    "desktop.screenshot.status": "桌面截图 observe 状态",
    "screenshot_status": "桌面截图状态",
    "desktop.observe.request": "创建远程截图 observe 请求 (P5.4.3 支持 --preview 自动缩略图)",
    "desktop.observe.status": "observe 请求状态",
    "desktop.observe.cancel": "取消 observe 请求",
    # Always-On Teammate & Sentry
    "teammate": "队友状态",
    "teammate.status": "队友状态",
    "teammate.check": "系统巡检",
    "teammate.pause": "暂停巡检",
    "teammate.resume": "恢复巡检",
    "teammate.pulse": "每日脉搏",
}


async def _tools(msg, port, _runner, _settings, _arg):
    lines = [
        "Agent 工具层",
        "",
        "Hybrid 诊断:",
        "  /diagnose [server|bot|logs|quick] — 采集事实 + Codex 分析",
        "  自然语言: 「为什么服务器慢」「诊断服务器」",
        "",
        "危险操作别名:",
        "  /restart telegram|feishu|maintain — 映射 systemd 单元，需确认",
        "",
    ]
    by_danger: dict[DangerLevel, list[str]] = {
        DangerLevel.READ: [],
        DangerLevel.WRITE_SAFE: [],
        DangerLevel.WRITE: [],
        DangerLevel.DESTRUCTIVE: [],
    }
    for name in sorted(TOOL_REGISTRY):
        spec = TOOL_REGISTRY[name]
        slashes = " ".join(_TOOL_SLASH.get(name, (f"/{name}",)))
        example = _TOOL_EXAMPLES.get(name, "")
        ex_part = f' · 例: "{example}"' if example else ""
        entry = f"  {slashes} — {name}: {spec.summary}{ex_part}"
        by_danger[spec.danger].append(entry)

    lines.append("READ (立即执行):")
    lines.extend(by_danger[DangerLevel.READ] or ["  (none)"])
    lines.append("")
    write_safe_entries = by_danger[DangerLevel.WRITE_SAFE]
    if write_safe_entries:
        lines.append("WRITE_SAFE (立即执行, 审计):")
        lines.extend(write_safe_entries)
        lines.append("")
    write_entries = by_danger[DangerLevel.WRITE]
    if write_entries:
        lines.append("WRITE (需确认):")
        lines.extend(write_entries)
        lines.append("")
    destruct_entries = by_danger[DangerLevel.DESTRUCTIVE]
    if destruct_entries:
        lines.append("DESTRUCTIVE (需确认):")
        lines.extend(destruct_entries)
        lines.append("")

    from personal_tools.registry import PERSONAL_TOOL_REGISTRY
    if PERSONAL_TOOL_REGISTRY:
        lines.append("Personal Tools (本地):")
        lines.append("  /note /notes /remind /reminders")
        lines.append("  /gmail_status /gmail_recent /gmail_search /gmail_read /email_send")
        lines.append("  /auth_google /google_status /calendar_today /calendar_search /contacts_search")
        lines.append("  /brief_today /brief_tomorrow /brief_settings /brief_enable /brief_disable /brief_probe")
        lines.append("  /github_status /github_issues /github_prs /github_ci /github_create_issue /github_comment")
        lines.append("  /plan_today /plan_dev /planner_health /inbox_triage /schedule_review /planners")
        for name in sorted(PERSONAL_TOOL_REGISTRY):
            if name == "browser.login":
                from conveyor.browser.browser_login_credentials import enabled as login_enabled
                if not login_enabled():
                    continue
            pspec = PERSONAL_TOOL_REGISTRY[name]
            lines.append(f"  {name} ({pspec.danger.value}): {pspec.summary}")
        lines.append("")

    lines += [
        "确认规则:",
        "  Telegram: 点内联按钮 ✅ 确认",
        "  文本 fallback: 回复「确认执行」",
        "  取消: 「取消」「算了」「no」",
        "  随意的「好/ok/是/y」不会确认（防误触）",
        "",
        "也可: tool load / tool ps",
    ]
    await port.reply(msg, "\n".join(lines))


async def _help(msg, port, _runner, _settings, _arg):
    text = (
        "Conveyor · 常用操作\n\n"
        "直接说你想做什么，例如：查一下服务器状态、帮我分析这个报错。\n"
        "接着追问即可；引用一条消息，可以明确你在问哪件事。\n\n"
        "直接说就行：\n"
        "• 帮我建个项目叫 todo-app\n"
        "• 迭代 3 个小时，把 todo-app 做好\n"
        "• 在 todo-app 上持续改进 2 小时：把首页做好\n"
        "• todo-app 进度怎么样了\n"
        "• 先停一下\n"
        "• 把 todo-app 接着做\n\n"
        "• 看任务进度：说“查看任务进度”，或 /status\n"
        "• 看上次结果：/last\n"
        "• 停止当前任务：/cancel\n"
        "• 清空当前对话：说“清空对话”，或 /chat_clear\n"
        "• 交给 Codex 深入处理上一问：/deep\n"
        "• 需要你处理的目标：/goals\n"
        "• 回复等待中的目标：/goal_reply <短编号> <你的回答>\n"
        "• 确认目标达成：/goal_done <短编号> · 停止目标：/goal_stop <短编号>\n\n"
        "更多示例：/nl_help · 完整命令：/commands"
    )
    from agent_coordination import agent_channel_routing
    if agent_channel_routing.authorized(_settings, msg):
        text = text.replace("更多示例：", "• 切换 Agent：说“切换助手”，或 /agents\n"
                            "• 接续会话：说“接着已有会话聊”，或 /conversations\n\n更多示例：")
    await port.reply(msg, text)


async def _commands(msg, port, _runner, _settings, _arg):
    from handlers.chat import chat_enabled

    text = "Codex Bot\n"
    from runner.types import configured_sandbox
    sandbox = configured_sandbox()
    if _settings is not None and chat_enabled(_settings):
        text += f"直接发文字 → 对话模型回复；需要动手时转 Codex（{sandbox}）\n"
        text += "/deep → 把上一个问题交给 Codex 用工具深入查\n"
    else:
        text += f"直接发文字 → 交给 Codex 处理（{sandbox}）\n"
    text += "记 xxx / /memo xxx → 写 MEMORY.md（不经 Codex）\n"
    text += "/status /last /diff /apply /discard /cancel\n"
    text += "/jobs [n] /memory [date] [cat] /journal [n]\n"
    if getattr(msg, "channel", None) == "telegram":
        text += "/workers — Workers/Agent 状态；/sessions /switch — 会话任务历史导航（只读）\n"
    text += "/health [full] [json] [nosecurity] /doctor /diag [since] /audit [stale-min]\n"
    text += "/security [since] /ratelimit [n] /metrics [n] /log [sel] /meta [sel]\n"
    text += "/smoke /editcheck /maintain [keep] /clean [keep] /run /fix\n"
    text += "/note <内容> /notes [关键词] /remind <内容+时间> /reminders\n"
    text += "/scheduler_status /scheduler_probe /scheduler_probe_live\n"
    text += "\n"
    text += "Gmail 邮件 (需要配置 GMAIL_BACKEND):\n"
    text += "/gmail_status — 连接状态\n"
    text += "/gmail_recent [n] — 最近邮件\n"
    text += "/gmail_search <关键词> — 搜索邮件\n"
    text += "/gmail_read <邮件ID> — 读取邮件\n"
    text += "/email_send <收件人> | <主题> | <正文> — 发送邮件 (需确认)\n"
    text += "\n"
    text += "Google 日历/联系人 (需要配置 OAuth):\n"
    text += "/auth_google — 授权 Google OAuth\n"
    text += "/google_status — OAuth 状态\n"
    text += "/calendar_today /calendar_tomorrow /calendar_week — 日程\n"
    text += "/calendar_search <关键词> — 搜索日程\n"
    text += "/calendar_create <标题> | <时间> | <描述> — 创建日程 (需确认)\n"
    text += "/contacts_search <关键词> — 搜索联系人\n"
    text += "\n"
    text += "Daily Briefing (每日简报):\n"
    text += "/brief_today — 今日简报\n"
    text += "/brief_tomorrow — 明日简报\n"
    text += "/brief_settings — 简报设置状态\n"
    text += "/brief_enable [HH:MM] — 启用每日简报\n"
    text += "/brief_disable — 禁用每日简报 (需确认)\n"
    text += "/brief_probe — 简报探针 (dry-run)\n"
    text += "\n"
    text += "GitHub (需要配置 GITHUB_TOKEN):\n"
    text += "/github_status — 连接状态\n"
    text += "/github_issues [open|closed|all|query] — 列出 Issues\n"
    text += "/github_issue <number> — 查看 Issue 详情\n"
    text += "/github_prs [open|closed|all] — 列出 PRs\n"
    text += "/github_pr <number> — 查看 PR 详情\n"
    text += "/github_ci [ref] — CI 状态\n"
    text += "/github_create_issue <标题> | <正文> — 创建 Issue (审计)\n"
    text += "/github_comment <number> | <正文> — 评论 (需确认)\n"
    text += "\n"
    text += "Planner (智能规划, 需要 Codex 分析):\n"
    text += "/plan_today — 今日优先级分析\n"
    text += "/plan_dev — 开发计划\n"
    text += "/planner_health — Planner 健康检查\n"
    text += "/inbox_triage — 邮件分类整理\n"
    text += "/schedule_review — 日程审查\n"
    text += "/planners — 列出所有 Planner\n"
    text += "\n"
    text += "Project Profiles (项目管理, P3.9):\n"
    text += "/projects — 列出项目\n"
    text += "/project_add <名称> | <类型> | <描述> — 添加项目\n"
    text += "/project_use <id> — 切换活跃项目\n"
    text += "/project_show [id] — 查看项目详情\n"
    text += "/project_remove <id> — 删除项目 (需确认)\n"
    text += "/project_progress [项目名或 owner/repo] — 查看项目进度\n"
    text += "/project_status [id] — 项目状态分析\n"
    text += "/project_health [id] — 项目健康检查\n"
    text += "/project_roadmap [id] — 项目 Roadmap\n"
    text += "/project_next [id] — 项目下一步行动\n"
    text += "/project_release_checklist [id] — 发布清单\n"
    text += "/project_brief [id] — 项目简报\n"
    text += "\n"
    text += "设置向导 (P3.10):\n"
    text += "/setup — 配置状态概览\n"
    text += "/setup_check — 设置检查清单\n"
    text += "/setup_project — 项目配置指南\n"
    text += "/setup_gmail — Gmail 配置指南\n"
    text += "/setup_google — Google OAuth 配置指南\n"
    text += "/setup_github — GitHub 配置指南\n"
    text += "\n"
    text += "项目导入/导出 (P3.11):\n"
    text += "/project_export [id] — 导出项目为 JSON\n"
    text += "/project_export_all — 导出所有项目\n"
    text += "/project_import <JSON> — 从 JSON 导入项目\n"
    text += "/project_template [type] — 查看项目模板\n"
    text += "\n"
    text += "File Search / Knowledge Base (P4.2):\n"
    text += "/files_roots — 列出搜索根目录\n"
    text += "/files_search <查询词> — 搜索文件\n"
    text += "/files_read <文件路径> — 读取文件\n"
    text += "/kb_index — 索引知识库\n"
    text += "/kb_status — 知识库状态\n"
    text += "/kb_search <查询词> — 搜索知识库\n"
    text += "/kb_collect_facts <查询词> — 收集本地文档证据 (KB优先)\n"
    text += "/project_docs <查询词> — 搜索项目文档\n"
    text += "自然语言: 「找一下文档里关于 deploy 的说明」「README 里有没有 Gmail 配置」\n"
    text += "\n"
    text += "Web / Research (P4.1):\n"
    text += "/web_fetch <url> — 获取网页内容\n"
    text += "/web_text <url> — 获取网页文本\n"
    text += "/web_headers <url> — 获取 HTTP headers\n"
    text += "/web_search <查询> — Web 搜索\n"
    text += "/research <问题> — Web 研究\n"
    text += "/project_research [id] <问题> — 项目研究\n"
    text += "\n"
    text += "本机运维快路径 (bypass Codex):\n"
    text += "/load /vps — 主机负载/内存/磁盘快照\n"
    text += "/htop — top 风格的进程帧 (htop 是 TUI)\n"
    text += "/ps [full confirm] — 进程快照，comm 默认；full confirm 才含 args\n"
    text += "自然语言 '看看我的负载' / '跑 htop 看看' / 'check vps load' 也走快路径。\n"
    text += "/tools — 列出 agent 工具层全部工具\n"
    text += "/diagnose [server|bot|logs|quick] — hybrid 主机诊断\n"
    text += "/restart telegram|feishu|maintain — 重启服务 (需确认)\n"
    text += "/audit_tools [n] — 查看危险工具审计日志\n"
    text += "/deploy_status — 查看最近部署状态\n"
    text += "/deploy_verify — P5.2 桌面截图 observe 部署就绪检查（不截屏）\n"
    text += "/context — 查看最近会话上下文\n"
    text += "/forget — 清除当前会话记录\n"
    text += "\n"
    text += "执行节点 (P5.0 + P5.6 Computer Use):\n"
    text += "/nodes /node_status — VPS + 可选 desktop 状态\n"
    text += "/computer_status [App] — Computer Use 状态与目标 App 能力等级\n"
    text += "/computer_arm [分钟] — 启用 Direct (免确认) 模式，TTL 默认 30 分钟 (需 DIRECT_ENABLED)\n"
    text += "/computer_task <目标> — 运行免确认 Computer Use 任务 (需 Direct 模式)\n"
    text += "/computer_retry [task_id] /computer_resume [task_id] — 从新 observe 重试失败或停止的任务\n"
    text += "/computer_stop — 立即停止当前电脑任务 (kill switch)\n"
    text += "/computer_screenshot /computer_observe — 一次性 observe/截图当前桌面\n"
    text += "/computer_action <json> — 执行单个允许清单内动作 (如 {\"action\":\"click\",\"x\":100,\"y\":100})\n"
    text += "/computer_log [task_id] — 查看任务轨迹或最近任务列表\n"
    text += "/desktop_screenshot_status /screenshot_status — 截图元数据/状态（不截屏）\n"
    text += "/observe_request /screenshot_request — 创建远程 observe 请求（支持 --preview 自动缩略图）\n"
    text += "/observe_preview /screenshot_preview — 显式请求并自动发送缩略图预览 (P5.4.3)\n"
    text += "/observe_status — 最近 observe 请求与截图元数据\n"
    text += "/observe_cancel <id> — 取消 pending/claimed 请求\n"
    text += "/observe_upload <id> — 申请手动上传截图的缩略图/预览 (P5.4)\n"
    text += "/screenshot_upload <id> — 申请手动上传指定截图的缩略图/预览 (P5.4)\n"
    text += "/upload_status — 最近上传请求与状态列表 (P5.4)\n"
    text += "/upload_cancel <id> — 取消 pending/claimed 上传请求 (P5.4)\n"
    text += "/upload_cleanup — 清理 VPS 上的临时上传文件 (P5.4)\n"
    text += "自然语言: '我的节点' / '机器状态' / 'MacBook 在线吗' / 'computer use status'\n"
    text += "P5.6 直接 Computer Use: Telegram/Feishu → Codex → 本地 cua-driver 实际控制鼠标键盘。\n"
    text += "默认全部关闭；需先 /computer_arm 或 CONVEYOR_COMPUTER_ALWAYS_DIRECT=true，且存在本地 cua-driver。\n"
    text += "敏感上下文 (密码/银行/支付/密钥串/系统设置/删除账户) 会被拦截并停止。\n"
    text += "\n"
    text += "目标闭环 (Supervisor goals，只在私聊里对老板本人有效):\n"
    text += "/goals — 需要你处理的目标（等待回复 / 进行中，最多 10 个）\n"
    text += "/goal_reply <短编号> <你的回答> — 回复等待中的目标，继续跑\n"
    text += "/goal_done <短编号> — 确认目标已达成\n"
    text += "/goal_stop <短编号> — 停止目标\n"
    text += "\n"
    text += "任务队列 (P3.8):\n"
    text += "/queue — 查看队列状态\n"
    text += "/queue_cancel <id> — 取消队列任务\n"
    text += "/queue_clear — 取消所有排队中的任务\n"
    text += "/queue_pause — 暂停队列自动出队\n"
    text += "/queue_resume — 恢复队列自动出队\n"
    text += "\n"
    text += "NL-first: 直接用自然语言描述需求即可，/nl_help 查看自然语言示例。"
    await port.reply(msg, text)


async def _nl_help(msg, port, _runner, _settings, _arg):
    """Show natural language command examples."""
    from handlers.nl_router import build_nl_help
    await port.reply(msg, build_nl_help())
