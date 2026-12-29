"""Argument extractors for handlers.intent."""
from __future__ import annotations

import re

from handlers.tools.restart_aliases import RESTART_ALIASES, RESTART_ALIASES_ZH


def _extract_service_arg(body: str) -> str:
    """Return a concrete conveyor unit name from natural-language restart
    intent, or '' when the target is ambiguous.

    Accepts both full systemd unit names and the friendly /restart
    aliases (English + Chinese). Order matters: full units first
    (longer matches win over substrings like 'telegram' inside a URL).
    """
    lower = body.lower()
    full_units = (
        "conveyor-feishu-bot",
        "conveyor-telegram-bot",
        "conveyor-maintain.timer",
    )
    for name in full_units:
        if name in lower:
            return name
    # Aliases: longest keys first so 'tg' does not shadow 'telegram'.
    alias_keys = sorted(
        list(RESTART_ALIASES.keys()) + list(RESTART_ALIASES_ZH.keys()),
        key=len,
        reverse=True,
    )
    for alias in alias_keys:
        if not alias:
            continue
        # Use word-boundary matching for ASCII aliases so 'tg' does not
        # match inside 'btg-bot'; Chinese aliases match as substrings.
        if any("\u4e00" <= ch <= "\u9fff" for ch in alias):
            if alias in body:
                return RESTART_ALIASES.get(alias) or RESTART_ALIASES_ZH[alias]
        else:
            pattern = r"(?<!\w)" + re.escape(alias) + r"(?!\w)"
            if re.search(pattern, lower):
                return RESTART_ALIASES.get(alias) or RESTART_ALIASES_ZH[alias]
    return ""


def _extract_log_arg(body: str) -> str:
    m = re.search(r"\b(\d{1,3})\s*(行|lines?)\b", body, re.IGNORECASE)
    if m:
        return m.group(1)
    if "feishu" in body.lower():
        return "conveyor-feishu-bot"
    if "telegram" in body.lower():
        return "conveyor-telegram-bot"
    return ""


def _extract_gmail_search_query(body: str) -> str:
    """Extract search query from natural language Gmail search intent.

    Examples:
        "搜索邮件 关于发票" → "发票"
        "找一下邮件里的快递" → "快递"
        "search email for invoice" → "invoice"
    """
    # Chinese: "搜索/搜/找 邮件 <query>"
    m = re.search(r"(?:搜索|搜|找|search)\s*(?:邮件|email|gmail|mail)\s*(?:里的?|中的|for)?\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # "邮件 搜索 <query>"
    m = re.search(r"(?:邮件|email)\s*(?:搜索|搜|找|search)\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return ""


def _extract_github_query(body: str) -> str:
    """Extract state/query from natural language GitHub intent.

    Examples:
        "看看 open issue" → "open"
        "列出 closed pr" → "closed"
        "查看所有 issue" → "all"
    """
    lower = body.lower()
    # Check for explicit state
    for state in ("open", "closed", "all", "merged"):
        if state in lower:
            return state
    # Check for Chinese state words
    if "关闭" in body or "已关" in body:
        return "closed"
    if "所有" in body or "全部" in body:
        return "all"
    return "open"


def _extract_web_search_query(body: str) -> str:
    """Extract search query from natural language web search intent.

    Examples:
        "搜索 Python asyncio" → "Python asyncio"
        "搜一下最新的 AI 新闻" → "最新的 AI 新闻"
        "search web for machine learning" → "machine learning"
    """
    # Chinese: "搜索/搜/搜一下/搜搜 <query>"
    m = re.search(r"(?:搜索|搜一下?|搜搜|search)\s*(?:网上|web|网页|internet|谷歌|google)?\s*(?:for|关于|关于)?\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # "网上搜索 <query>"
    m = re.search(r"(?:网上|web|internet)\s*(?:搜索|搜|search|查|找)\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # English: "search for <query>" / "look up <query>"
    m = re.search(r"(?:search\s+for|look\s+up)\s+(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return ""


def _extract_research_query(body: str) -> str:
    """Extract research question from natural language research intent.

    Examples:
        "研究一下 Python 异步编程" → "Python 异步编程"
        "帮我调研一下 AI 编程助手" → "AI 编程助手"
        "research about LLM agents" → "LLM agents"
    """
    # Chinese: "研究/调研/调查 一下 <query>"
    m = re.search(r"(?:研究|调研|调查)\s*(?:一下|看看)?\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # "帮我研究/调研 <query>"
    m = re.search(r"(?:帮我|请)\s*(?:研究|调研|调查|查查)\s*(?:一下|看看)?\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # "深入了解/详细了解 <query>"
    m = re.search(r"(?:深入了解|详细了解)\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # English: "research about <query>" / "learn about <query>"
    m = re.search(r"(?:research|learn|find\s+out)\s+(?:about|on)?\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return ""


def _extract_file_search_query(body: str) -> str:
    """Extract search query from natural language file search intent.

    Examples:
        "找一下文档里关于 deploy 的说明" → "deploy"
        "README 里有没有 Gmail 配置步骤" → "Gmail 配置步骤"
        "项目文档怎么说 scheduler" → "scheduler"
        "根据本地文档总结安装流程" → "安装流程"
        "查一下我 notes 里关于 OAuth 的内容" → "OAuth"
    """
    # Chinese: "找一下/查找/搜索 文档里关于 <query>"
    m = re.search(r"(?:找一下|查找|搜索|搜)\s*(?:文档|文件|file|doc)?\s*(?:里|中|内)?\s*(?:关于|about)?\s*(.+)", body, re.IGNORECASE)
    if m:
        query = m.group(1).strip()
        # Remove trailing "的说明/内容/步骤" etc.
        query = re.sub(r"\s*(的|之|的说明|的内容|的步骤|的配置|contains)$", "", query, flags=re.IGNORECASE)
        if query:
            return query
    # "README/文档 里有没有 <query>"
    m = re.search(r"(?:README|文档|说明|doc)\s*(?:里|中)?\s*(?:有没有|怎么说|contains)\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # "notes/笔记 里关于 <query>"
    m = re.search(r"(?:notes|笔记|备忘)\s*(?:里|中)?\s*(?:关于|about|有没有)\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # "知识库里搜索 <query>"
    m = re.search(r"(?:知识库|kb|knowledge\s*base)\s*(?:里|中)?\s*(?:搜索|search|关于|about)\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # "根据本地文档总结 <query>"
    m = re.search(r"(?:根据|based\s+on|from)\s*(?:本地|local|文档|doc)\s*(?:总结|summarize)\s*(.+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return ""
