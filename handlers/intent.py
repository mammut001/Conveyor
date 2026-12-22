"""handlers/intent.py — lightweight intent router for the agent tool layer.

Routes free-text messages to one of three paths:
- deterministic: run registered tools directly (no Codex)
- hybrid: collect tool facts, then pass to Codex for analysis
- llm: open-ended coding/debugging → Codex only

Conservative matching: false negatives preferred over hijacking
coding requests.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from handlers.ops import detect_ops_intent
from handlers.tools.diagnose import DIAGNOSE_MODES
from handlers.tools.registry import TOOL_REGISTRY

# Ensure builtin tools are registered before route_intent uses TOOL_REGISTRY.
import handlers.tools.executors  # noqa: F401
from handlers.intent_args import (
    _extract_service_arg,
    _extract_log_arg,
    _extract_gmail_search_query,
    _extract_github_query,
    _extract_web_search_query,
    _extract_research_query,
    _extract_file_search_query,
)
from handlers.intent_patterns import (
    _HYBRID_PATTERNS,
    _HYBRID_DEFAULT_TOOLS,
    _DIAGNOSE_SERVER_PATTERNS,
    _DIAGNOSE_BOT_PATTERNS,
    _DIAGNOSE_LOGS_PATTERNS,
    _CODING_GUARD,
    _DISK_PATTERNS,
    _LOGS_PATTERNS,
    _SERVICE_PATTERNS,
    _GIT_PATTERNS,
    _RESTART_PATTERNS,
    _GMAIL_STATUS_PATTERNS,
    _GMAIL_RECENT_PATTERNS,
    _GMAIL_SEARCH_PATTERNS,
    _EMAIL_SEND_PATTERNS,
    _CALENDAR_TODAY_PATTERNS,
    _CALENDAR_TOMORROW_PATTERNS,
    _CALENDAR_WEEK_PATTERNS,
    _CALENDAR_SEARCH_PATTERNS,
    _CALENDAR_CREATE_PATTERNS,
    _CONTACTS_SEARCH_PATTERNS,
    _GOOGLE_AUTH_PATTERNS,
    _BRIEFING_TODAY_PATTERNS,
    _BRIEFING_TOMORROW_PATTERNS,
    _BRIEFING_STATUS_PATTERNS,
    _BRIEFING_ENABLE_PATTERNS,
    _BRIEFING_DISABLE_PATTERNS,
    _GITHUB_STATUS_PATTERNS,
    _GITHUB_ISSUES_PATTERNS,
    _GITHUB_ISSUE_DETAIL_PATTERNS,
    _GITHUB_PRS_PATTERNS,
    _GITHUB_PR_DETAIL_PATTERNS,
    _GITHUB_CI_PATTERNS,
    _GITHUB_CREATE_ISSUE_PATTERNS,
    _GITHUB_COMMENT_PATTERNS,
    _PLANNER_TODAY_PATTERNS,
    _PLANNER_DEV_PATTERNS,
    _PLANNER_HEALTH_PATTERNS,
    _PLANNER_TRIAGE_PATTERNS,
    _PLANNER_SCHEDULE_PATTERNS,
    _PROJECT_LIST_PATTERNS,
    _PROJECT_USE_PATTERNS,
    _PROJECT_NEXT_PATTERNS,
    _PROJECT_HEALTH_PATTERNS,
    _PROJECT_ROADMAP_PATTERNS,
    _PROJECT_RELEASE_PATTERNS,
    _FILE_SEARCH_PATTERNS,
    _WEB_FETCH_PATTERNS,
    _TEAMMATE_STATUS_PATTERNS,
    _TEAMMATE_CHECK_PATTERNS,
    _TEAMMATE_PAUSE_PATTERNS,
    _TEAMMATE_RESUME_PATTERNS,
    _TEAMMATE_PULSE_PATTERNS,
    _NODES_STATUS_PATTERNS,
    _SCREENSHOT_STATUS_PATTERNS,
    _DESKTOP_UPLOAD_PATTERNS,
    _OBSERVE_REQUEST_PATTERNS,
    _ASCII_VERBS,
    _CJK_VERBS,
    _VERB_GROUP,
    _CJK_NOUN,
    _ASCII_NOUN,
    _NOUN_GROUP,
    _COMPUTER_USE_PATTERNS,
    _CJK_TASK_VERBS,
    _TASK_APP,
    _COMPUTER_TASK_PATTERNS,
    _DESKTOP_FOLLOWUP,
    _COMPUTER_RETRY_PATTERNS,
    _WEB_SEARCH_PATTERNS,
    _RESEARCH_PATTERNS,
)

RouteKind = Literal["deterministic", "hybrid", "llm"]


@dataclass(frozen=True)
class RouteResult:
    kind: RouteKind
    tools: tuple[str, ...] = ()
    tool_items: tuple[tuple[str, str], ...] = ()
    question: str = ""
    arg: str = ""


def is_desktop_followup(text: str) -> bool:
    body = (text or "").strip()
    if not body or len(body) > 32:
        return False
    return _DESKTOP_FOLLOWUP.match(body) is not None


def desktop_followup_route(settings: object, text: str) -> RouteResult | None:
    """Route a short follow-up click when the previous desktop thread is fresh."""
    if not is_desktop_followup(text):
        return None
    if settings is None or not hasattr(settings, "codex_memory_root"):
        return None
    from conveyor.desktop.desktop_computer_requests import contains_blocked_keyword, load_computer_session

    body = (text or "").strip()
    if detect_ops_intent(body) is not None:
        return None
    if contains_blocked_keyword(settings, body):  # type: ignore[arg-type]
        return None
    if load_computer_session(settings) is None:  # type: ignore[arg-type]
        return None
    return RouteResult(kind="deterministic", tools=("computer.task",), arg=body)


def project_progress_route(text: str) -> RouteResult | None:
    """Only explicit progress questions; mutations continue through normal routing."""
    body = (text or "").strip()
    command = re.fullmatch(r"/project_progress(?:\s+(.+))?", body)
    if command:
        return RouteResult(kind="deterministic", tools=("project.progress",), arg=command.group(1) or "")
    match = re.fullmatch(
        r"(?:请)?(?:查看|查询|看看)?\s*([A-Za-z0-9_./-]+|当前项目|这个项目)\s*(?:项目)?(?:的)?(?:最近|最新)?(?:进度|进展)(?:如何|怎么样|怎样|啥样)?[？?]?", body,
    )
    if not match:
        return None
    selector = match.group(1)
    return RouteResult(kind="deterministic", tools=("project.progress",),
                       arg="" if selector in {"当前项目", "这个项目"} else selector)


def route_intent(text: str) -> RouteResult:
    """Classify user text into deterministic / hybrid / llm path."""
    body = (text or "").strip()
    if not body:
        return RouteResult(kind="llm")

    progress = project_progress_route(body)
    if progress is not None:
        return progress

    # Execution-node patterns run BEFORE the generic
    # ``detect_ops_intent`` (``机器状态``/``主机状态`` would
    # otherwise match the load snapshot pattern). The desktop
    # A phrase that names a target machine (Mac / MacBook / 本机 / desktop) is
    # almost always a nodes.status or computer.status query,
    # not a load query.
    for pat in _NODES_STATUS_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("nodes.status",))
    for pat in _SCREENSHOT_STATUS_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("desktop.observe.status",))
    for pat in _DESKTOP_UPLOAD_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("desktop.upload.request",))
    for pat in _OBSERVE_REQUEST_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("desktop.observe.request",))
    for pat in _COMPUTER_RETRY_PATTERNS:
        if pat.search(body):
            match = re.search(r"\bctsk_[0-9TZ]+_[a-f0-9]{8}\b", body, re.IGNORECASE)
            return RouteResult(
                kind="deterministic",
                tools=("computer.retry",),
                arg=match.group(0) if match else "",
            )
    for pat in _COMPUTER_TASK_PATTERNS:
        if pat.search(body):
            # "帮我运行 htop" shares the 帮我+运行 verb with a desktop
            # task. Host snapshots stay on the ops fast path below.
            if detect_ops_intent(body) is not None:
                break
            return RouteResult(kind="deterministic", tools=("computer.task",), arg=body)
    for pat in _COMPUTER_USE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("computer.status",))

    # Explicit ops/tool requests win over hybrid diagnosis patterns.
    # "帮我运行 htop 看看我的 vps" is a snapshot request, not analysis.
    ops_kind = detect_ops_intent(body)
    if ops_kind == "htop":
        return RouteResult(kind="deterministic", tools=("htop",))
    if ops_kind == "ps":
        return RouteResult(kind="deterministic", tools=("ps",))
    if ops_kind == "load":
        return RouteResult(kind="deterministic", tools=("load",))

    for pat in _RESTART_PATTERNS:
        if pat.search(body):
            arg = _extract_service_arg(body)
            if arg:
                return RouteResult(
                    kind="deterministic",
                    tools=("service_restart",),
                    arg=arg,
                )
            # Ambiguous restart (e.g. "重启 bot" / "重启服务"). Fall
            # through to llm so Codex can ask which one, instead of
            # silently defaulting to conveyor-telegram-bot. We embed a
            # short clarification directive alongside the original
            # text so the user message is preserved.
            return RouteResult(
                kind="llm",
                question=(
                    "用户发了重启请求但目标不明确，原文：\n"
                    f"{body}\n\n"
                    "请用简短中文反问「要重启 telegram、feishu 还是 maintain？」"
                    "不要调用任何工具，不要编造主机状态。"
                ),
                arg="",
            )
    for pat in _DISK_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("disk",))
    for pat in _LOGS_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("logs",), arg=_extract_log_arg(body))
    for pat in _SERVICE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("service_status",))
    for pat in _GIT_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("git_status",))

    # Always-On Teammate & Sentry intent
    for pat in _TEAMMATE_CHECK_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("teammate.check",))
    for pat in _TEAMMATE_PAUSE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("teammate.pause",))
    for pat in _TEAMMATE_RESUME_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("teammate.resume",))
    for pat in _TEAMMATE_STATUS_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("teammate.status",))
    for pat in _TEAMMATE_PULSE_PATTERNS:
        if pat.search(body):
            arg = "morning" if any(w in body for w in ("早", "晨")) else ("evening" if any(w in body for w in ("晚", "总结")) else "auto")
            return RouteResult(kind="deterministic", tools=("teammate.pulse",), arg=arg)

    # Gmail / email intent (P3.3) — before hybrid so "邮件" doesn't hijack to ops
    for pat in _GMAIL_STATUS_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("gmail.status",))
    for pat in _GMAIL_RECENT_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("gmail.recent",))
    for pat in _GMAIL_SEARCH_PATTERNS:
        if pat.search(body):
            # Extract search query if present
            query = _extract_gmail_search_query(body)
            return RouteResult(kind="deterministic", tools=("gmail.search",), arg=query)
    for pat in _EMAIL_SEND_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="llm", question=(
                "用户想发邮件，但需要收件人、主题和正文。请用中文问用户："
                "「发给谁？主题和正文分别是什么？」"
            ))

    # Planner intent (P3.7) — hybrid: collect facts, then Codex analysis
    # Must come BEFORE calendar patterns since "今天日程安排" is a planner
    # request (schedule_review), not a simple calendar.today lookup.
    from personal_tools.planner import (
        DAILY_PRIORITY, DEV_PLAN, PROJECT_HEALTH, INBOX_TRIAGE, SCHEDULE_REVIEW,
    )
    for pat in _PLANNER_TODAY_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="hybrid", tool_items=DAILY_PRIORITY.tool_items, question="今日优先级分析")
    for pat in _PLANNER_DEV_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="hybrid", tool_items=DEV_PLAN.tool_items, question="开发计划")
    for pat in _PLANNER_HEALTH_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="hybrid", tool_items=PROJECT_HEALTH.tool_items, question="项目健康检查")
    for pat in _PLANNER_TRIAGE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="hybrid", tool_items=INBOX_TRIAGE.tool_items, question="邮件分类整理")
    for pat in _PLANNER_SCHEDULE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="hybrid", tool_items=SCHEDULE_REVIEW.tool_items, question="日程审查")

    # Project intent (P3.9) — conservative matching
    for pat in _PROJECT_LIST_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("projects.list",))
    for pat in _PROJECT_USE_PATTERNS:
        if pat.search(body):
            # Try to extract project ID
            m = re.search(r"(\d+)", body)
            arg = m.group(1) if m else ""
            return RouteResult(kind="deterministic", tools=("projects.use",), arg=arg)
    for pat in _PROJECT_NEXT_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("project.next",))
    for pat in _PROJECT_HEALTH_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("project.health",))
    for pat in _PROJECT_ROADMAP_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("project.roadmap",))
    for pat in _PROJECT_RELEASE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("project.release_checklist",))

    # File Search / Knowledge Base intent (P4.2 / P4.2.1)
    # Routes to hybrid via kb.collect_facts which tries KB first, then file search.
    for pat in _FILE_SEARCH_PATTERNS:
        if pat.search(body):
            query = _extract_file_search_query(body)
            if query:
                return RouteResult(kind="deterministic", tools=("kb.collect_facts",), arg=query)
            return RouteResult(kind="llm", question=(
                "用户想搜索本地文件/文档，但没有提供搜索词。请用简短中文问用户："
                "「想搜什么关键词？」"
            ))

    # Web / Research intent (P4.1)
    for pat in _WEB_FETCH_PATTERNS:
        if pat.search(body):
            # Extract URL if present
            m = re.search(r'(https?://\S+)', body)
            arg = m.group(1) if m else ""
            if arg:
                return RouteResult(kind="deterministic", tools=("web.fetch",), arg=arg)
            return RouteResult(kind="llm", question=(
                "用户想获取网页内容，但没有提供 URL。请用简短中文问用户："
                "「请提供要获取的网页地址。」"
            ))
    for pat in _WEB_SEARCH_PATTERNS:
        if pat.search(body):
            # Extract search query
            query = _extract_web_search_query(body)
            if query:
                return RouteResult(kind="deterministic", tools=("web.search",), arg=query)
            return RouteResult(kind="llm", question=(
                "用户想搜索网页，但没有提供搜索词。请用简短中文问用户："
                "「想搜什么？」"
            ))
    for pat in _RESEARCH_PATTERNS:
        if pat.search(body):
            # Extract research question
            query = _extract_research_query(body)
            if query:
                return RouteResult(kind="deterministic", tools=("research.run",), arg=query)
            return RouteResult(kind="llm", question=(
                "用户想进行研究，但没有提供研究问题。请用简短中文问用户："
                "「想研究什么？」"
            ))

    # Calendar intent (P3.4)
    for pat in _CALENDAR_TODAY_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("calendar.today",))
    for pat in _CALENDAR_TOMORROW_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("calendar.tomorrow",))
    for pat in _CALENDAR_WEEK_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("calendar.week",))
    for pat in _CALENDAR_SEARCH_PATTERNS:
        if pat.search(body):
            query = _extract_gmail_search_query(body)  # reuse extraction
            return RouteResult(kind="deterministic", tools=("calendar.search",), arg=query)
    for pat in _CALENDAR_CREATE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="llm", question=(
                "用户想创建日程，但需要标题、时间和描述。请用简短中文问用户："
                "「日程标题、时间（如明天 14:00-15:00）和可选描述分别是什么？」"
            ))

    # Contacts intent (P3.4)
    for pat in _CONTACTS_SEARCH_PATTERNS:
        if pat.search(body):
            query = _extract_gmail_search_query(body)  # reuse extraction
            return RouteResult(kind="deterministic", tools=("contacts.search",), arg=query)

    # Google OAuth intent (P3.4)
    for pat in _GOOGLE_AUTH_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("google.status",))

    # Daily Briefing intent (P3.5)
    for pat in _BRIEFING_TODAY_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("briefing.today",))
    for pat in _BRIEFING_TOMORROW_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("briefing.tomorrow",))
    for pat in _BRIEFING_STATUS_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("briefing.status",))
    for pat in _BRIEFING_ENABLE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("briefing.enable",))
    for pat in _BRIEFING_DISABLE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("briefing.disable",))

    # GitHub intent (P3.6)
    for pat in _GITHUB_STATUS_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("github.status",))
    # Issue detail patterns must come before issues list patterns
    for pat in _GITHUB_ISSUE_DETAIL_PATTERNS:
        if pat.search(body):
            m = re.search(r"#?\s*(\d+)", body)
            if m:
                return RouteResult(kind="deterministic", tools=("github.issue",), arg=m.group(1))
    for pat in _GITHUB_ISSUES_PATTERNS:
        if pat.search(body):
            query = _extract_github_query(body)
            return RouteResult(kind="deterministic", tools=("github.issues",), arg=query)
    # PR detail patterns must come before PRs list patterns
    for pat in _GITHUB_PR_DETAIL_PATTERNS:
        if pat.search(body):
            m = re.search(r"#?\s*(\d+)", body)
            if m:
                return RouteResult(kind="deterministic", tools=("github.pr",), arg=m.group(1))
    for pat in _GITHUB_PRS_PATTERNS:
        if pat.search(body):
            query = _extract_github_query(body)
            return RouteResult(kind="deterministic", tools=("github.prs",), arg=query)
    for pat in _GITHUB_CI_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="deterministic", tools=("github.ci",))
    for pat in _GITHUB_CREATE_ISSUE_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="llm", question=(
                "用户想创建 GitHub Issue，但需要标题和正文。请用简短中文问用户："
                "「Issue 标题和正文分别是什么？」"
            ))
    for pat in _GITHUB_COMMENT_PATTERNS:
        if pat.search(body):
            return RouteResult(kind="llm", question=(
                "用户想在 GitHub Issue/PR 上评论，但需要编号和评论内容。请用简短中文问用户："
                "「Issue/PR 编号是多少？评论内容是什么？」"
            ))

    tool_match = _match_explicit_tool(body)
    if tool_match is not None:
        return RouteResult(kind="deterministic", tools=(tool_match,))

    if not _CODING_GUARD.search(body):
        for pat in _DIAGNOSE_BOT_PATTERNS:
            if pat.search(body):
                return RouteResult(
                    kind="hybrid",
                    tool_items=DIAGNOSE_MODES["bot"],
                    question=body,
                )
        for pat in _DIAGNOSE_LOGS_PATTERNS:
            if pat.search(body):
                return RouteResult(
                    kind="hybrid",
                    tool_items=DIAGNOSE_MODES["logs"],
                    question=body,
                )
        for pat in _DIAGNOSE_SERVER_PATTERNS:
            if pat.search(body):
                return RouteResult(
                    kind="hybrid",
                    tool_items=DIAGNOSE_MODES["server"],
                    question=body,
                )

    # Hybrid: diagnosis / analysis questions (tools first, then Codex).
    for pat in _HYBRID_PATTERNS:
        if pat.search(body):
            return RouteResult(
                kind="hybrid",
                tools=_HYBRID_DEFAULT_TOOLS,
                question=body,
            )

    # NL router fallback (P4.3): handles additional domains not covered above.
    from handlers.nl_router import classify_nl, NLCategory
    nl = classify_nl(body)
    if nl.category == NLCategory.READ_DETERMINISTIC and nl.tool_name:
        return RouteResult(kind="deterministic", tools=(nl.tool_name,), arg=nl.arg)
    if nl.category == NLCategory.READ_HYBRID and nl.tool_name:
        return RouteResult(kind="deterministic", tools=(nl.tool_name,), arg=nl.arg)
    if nl.category == NLCategory.WRITE_SAFE_AUTO and nl.tool_name:
        return RouteResult(kind="deterministic", tools=(nl.tool_name,), arg=nl.arg)
    if nl.category == NLCategory.WRITE_CONFIRM_PREVIEW and nl.tool_name:
        # WRITE/DESTRUCTIVE — route to tool which will handle confirmation
        return RouteResult(kind="deterministic", tools=(nl.tool_name,), arg=nl.arg)
    if nl.category == NLCategory.CLARIFY and nl.question:
        return RouteResult(kind="llm", question=nl.question)

    return RouteResult(kind="llm")


# Natural-language desktop controls. The web chat box used to send these to
# the chat model; Telegram and Feishu already run them through dispatch.
COMPUTER_CHAT_TOOLS = frozenset({
    "computer.task",
    "computer.retry",
    "computer.stop",
    "computer.status",
})
COMPUTER_STOP_TEXTS = frozenset({
    "停下",
    "别动",
    "停止操作",
    "stop computer",
    "cancel computer task",
})


def computer_chat_route(text: str, settings: object | None = None) -> RouteResult | None:
    """Desktop route for a chat box, or None when the chat model should answer."""
    body = (text or "").strip()
    if not body:
        return None
    if body.lower() in COMPUTER_STOP_TEXTS:
        return RouteResult(kind="deterministic", tools=("computer.stop",), arg="")
    route = route_intent(body)
    if route.kind == "deterministic" and (set(route.tools or ()) & COMPUTER_CHAT_TOOLS):
        return route
    if settings is None:
        return None
    return desktop_followup_route(settings, body)


def computer_chat_budget_seconds(settings: object, text: str) -> float | None:
    """How long a web chat stream may stay open for this desktop turn."""
    if computer_chat_route(text, settings) is None:
        return None
    raw = getattr(settings, "conveyor_computer_max_seconds", 600) or 600
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        seconds = 600.0
    if seconds < 1:
        seconds = 600.0
    return seconds + 60.0


def _match_explicit_tool(body: str) -> str | None:
    m = re.match(r"^(?:tool|run\s+tool)\s+(\w+)\s*$", body.strip(), re.IGNORECASE)
    if m and m.group(1) in TOOL_REGISTRY:
        return m.group(1)
    return None


def list_tool_names() -> tuple[str, ...]:
    return tuple(TOOL_REGISTRY.keys())
