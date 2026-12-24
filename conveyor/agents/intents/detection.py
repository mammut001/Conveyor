"""Deterministic intent and status pattern detection."""

from __future__ import annotations

import re
from dataclasses import dataclass

MIN_DURATION_MINUTES = 30
MAX_DURATION_MINUTES = 1440
MAX_GOAL_TITLE_CHARS = 24
MAX_PROJECT_DESCRIPTION_CHARS = 300


@dataclass(frozen=True)
class Intent:
    kind: str  # "create_project" | "start_timed_goal"
    project_name: str | None = None
    duration_minutes: int | None = None
    original_duration_minutes: int | None = None
    goal_text: str = ""
    mentions_github: bool = False


# ---------------------------------------------------------------------------
# Deterministic NL detection & Chinese/English numeral helpers
# ---------------------------------------------------------------------------

_CN_DIGITS: dict[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
    "十一": 11,
    "十二": 12,
    "十三": 13,
    "十四": 14,
    "十五": 15,
    "十六": 16,
    "十七": 17,
    "十八": 18,
    "十九": 19,
    "二十": 20,
    "二十一": 21,
    "二十二": 22,
    "二十三": 23,
    "二十四": 24,
}

# Sentences matching these patterns are questions, past reports, hypotheticals,
# or negations — never trigger an execution intent on them.
_NEGATIVE_INTERROGATIVE_RE = re.compile(
    r"(?:"
    r"怎么|如何|怎样|为啥|为什么|为何|多少钱|多少|几块钱|"
    r"是什么|什么是|啥是|什么叫|什么意思|有什么用|区别|教程|步骤|原理|"
    r"能不能解释|可以解释|介绍下|介绍一下|"
    r"\bwhat\s+is\b|\bwhat's\b|\bhow\s+to\b|\bhow\s+do\b|\bhow\s+much\b|"
    r"\bwhy\s+(?:is|are|do|does|did|would)\b"
    r")",
    re.IGNORECASE,
)

_QUESTION_ENDING_RE = re.compile(r"[?？]\s*$")
_PAST_TIME_RE = re.compile(
    r"(?:昨天|前天|上周|上个月|上星期|刚才|刚刚|曾经|以前|之前|上次|"
    r"\byesterday\b|\blast\s+(?:week|night|month)\b|\balready\s+(?:created|iterated|ran)\b)",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"(?:^|[\s，,。！!])(?:不要|别|不用|不必|不能|不可|取消|不想|没想|没打算|"
    r"如果|要是|假如|假设|听说|别人说|"
    r"\bdon't\b|\bdo\s+not\b|\bshouldn't\b|\bwouldn't\b)",
    re.IGNORECASE,
)
_REQUEST_LEAD_RE = re.compile(
    r"^\s*(?:请|麻烦|帮我|给我|替我|你来|你可以|你能|我想|我要|准备|打算|继续|开始|再|"
    r"please\b|can\s+you\b|could\s+you\b|let's\b)",
    re.IGNORECASE,
)
_PAST_VERB_LE_RE = re.compile(
    r"(?:^|我)\s*(?:已经)?\s*(?:创建|新建|建|迭代|跑|干|改)了(?!(?:个新|个|一下))",
)
_EN_PAST_VERB_RE = re.compile(r"\bi\s+(?:created|made|iterated|ran|worked)\b", re.IGNORECASE)

_GITHUB_RE = re.compile(r"\bgithub\b", re.IGNORECASE)

_STOP_NAME_TOKENS = frozenset({
    "github",
    "repo",
    "repository",
    "project",
    "please",
    "pls",
    "here",
    "now",
    "on",
    "in",
    "for",
    "with",
    "to",
    "and",
    "or",
    "the",
    "a",
    "an",
    "项目",
    "仓库",
    "代码库",
    "的",
    "吧",
    "呀",
    "啊",
    "呢",
    "吗",
    "了",
})

# Project creation regexes (ordered from most explicit to bare noun).
_CREATE_PREFIX = r"(?:(?:帮我|给我|替我|麻烦|请你|请|我要|我想|来)\s*)*"
_CREATE_VERB = r"(?:创建|新建|建立|建|开|初始化|搞|弄)"
_CREATE_ART = r"(?:(?:一个|个)?\s*(?:新的|新)|一个|个)?"
_REPO_NOUN = r"(?:(?:GitHub|github)\s*)?(?:repo|repository|Git\s*仓库|git\s*仓库|仓库|项目|代码库)"
_NAME_INTRO = r"(?:叫(?:做)?|名为|名称(?:为|是)|名字(?:叫|为|是)|named|called|name\s*[:=]?)"
_NAME_TOKEN = r"[`\"'「『]?([^\s,，.。!！?？;；:：\"'`」』]+)[`\"'」』]?"

_ZH_CREATE_NAMED_BEFORE_NOUN_RE = re.compile(
    rf"{_CREATE_PREFIX}{_CREATE_VERB}\s*{_CREATE_ART}\s*(?:GitHub\s*|github\s*)?"
    rf"{_NAME_INTRO}\s*{_NAME_TOKEN}\s*的\s*{_REPO_NOUN}",
    re.IGNORECASE,
)
_ZH_CREATE_NAME_BETWEEN_RE = re.compile(
    rf"{_CREATE_PREFIX}{_CREATE_VERB}\s*([A-Za-z0-9][A-Za-z0-9._-]{{0,79}})\s*(?:这个)?\s*{_REPO_NOUN}",
    re.IGNORECASE,
)
_ZH_CREATE_NAMED_AFTER_NOUN_RE = re.compile(
    rf"{_CREATE_PREFIX}{_CREATE_VERB}\s*{_CREATE_ART}\s*{_REPO_NOUN}"
    rf"(?:\s*[，,:：]?\s*{_NAME_INTRO}\s*{_NAME_TOKEN}|\s+([A-Za-z0-9][A-Za-z0-9._-]{{0,79}}))?",
    re.IGNORECASE,
)
_EN_CREATE_PREFIX = r"(?:(?:please|pls|can\s+you|could\s+you)\s+)*"
_EN_CREATE_ART = r"(?:(?:a|an)\s+(?:new\s+)?|new\s+)?"
_EN_CREATE_RE = re.compile(
    rf"(?:^|\b){_EN_CREATE_PREFIX}(?:create|make|init(?:ialize)?|new)\s+{_EN_CREATE_ART}(?:github\s+)?(?:repo|repository|project)"
    rf"(?:\s+(?:named|called)\s+{_NAME_TOKEN}|\s+([A-Za-z0-9][A-Za-z0-9._-]{{0,79}}))?",
    re.IGNORECASE,
)
_CREATE_STRIP_ART = r"(?:(?:一个|个)?\s*(?:新的|新)|一个|个)?"
_ZH_CREATE_PHRASE_RE = re.compile(
    rf"{_CREATE_PREFIX}{_CREATE_VERB}\s*{_CREATE_STRIP_ART}\s*{_REPO_NOUN}",
    re.IGNORECASE,
)
_EN_CREATE_PHRASE_RE = re.compile(
    rf"(?:^|\b){_EN_CREATE_PREFIX}(?:create|make|init(?:ialize)?|new)\s+{_EN_CREATE_ART}(?:github\s+)?(?:repo|repository|project)\b",
    re.IGNORECASE,
)
_ASCII_NAME_TOKEN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}"
_ASCII_NAME_RE = re.compile(rf"^{_ASCII_NAME_TOKEN}$")
_CLAUSE_END_RE = r"(?=\s*(?:$|[，,。!！?？;；:：、\r\n]|\.(?=$|\s)))"
_LATER_NAME_INTRO = r"(?:名字(?:叫|为|是)|名称(?:为|是)|名为|named|called)"
_EXPLICIT_NAME_PHRASE_RE = re.compile(
    rf"(?:^|[，,;；:：\s]){_LATER_NAME_INTRO}\s*{_NAME_TOKEN}{_CLAUSE_END_RE}",
    re.IGNORECASE,
)
_CLAUSE_CALL_NAME_RE = re.compile(
    rf"(?:^|[，,;；:：\s])叫(?:做)?\s*[`\"'「『]?({_ASCII_NAME_TOKEN})[`\"'」』]?{_CLAUSE_END_RE}",
    re.IGNORECASE,
)
_ZH_BARE_CREATE_BEFORE_RE = re.compile(r"(?:^|[，,;；。！!？?：:、\r\n]|\.(?=\s))\s*$")
_ZH_BARE_CREATE_AFTER_RE = re.compile(
    r"^\s*(?:$|[,，.。!！?？;；:：、\r\n]|(?:吧|呗|可以吗|好吗|行吗)(?=$|[\s,，.。!！?？;；:：、\r\n]))"
)

# Timed goal regexes.
_HOUR_CN_TOKENS = "|".join(sorted(_CN_DIGITS.keys(), key=len, reverse=True))
_DURATION_PATTERN = (
    rf"(?:"
    rf"(?P<half>半)\s*个?\s*小时"
    rf"|(?P<num_half>{_HOUR_CN_TOKENS}|\d+)\s*个?\s*半\s*小时"
    rf"|(?P<num_hours_half>{_HOUR_CN_TOKENS}|\d+)\s*个?\s*小时半"
    rf"|(?P<hours_num>\d+(?:\.\d+)?)\s*(?:个?\s*小时|hours?|hrs?|h\b)"
    rf"|(?P<hours_cn>{_HOUR_CN_TOKENS})\s*个?\s*小时"
    rf"|(?P<mins>\d+)\s*(?:分钟|mins?|minutes?)"
    rf")"
)
_TIMED_ACTION_ZH = (
    r"(?:持续(?:改进|优化|开发|改|跑|干|做)|连续(?:迭代|跑|干|改)|一直(?:迭代|跑|干|改)|"
    r"自动(?:迭代|跑|改)|迭代|跑|干|改)"
)
_TIMED_ACTION_EN = r"(?:\biterate\b|\bkeep\s+(?:working|improving)\b|\bwork\b|\brun\b|\bimprove\b)"

_TIMED_VERB_DURATION_RE = re.compile(
    rf"(?:{_TIMED_ACTION_ZH}|{_TIMED_ACTION_EN})"
    rf"(?:\s*(?:个|一下|上|了))?"
    rf"(?:\s*(?:on\s+[A-Za-z0-9][A-Za-z0-9._-]{{0,79}}))?"
    rf"(?:\s*(?:for|大约|大概|约))?\s*{_DURATION_PATTERN}",
    re.IGNORECASE,
)
_DURATION_VERB_RE = re.compile(
    rf"{_DURATION_PATTERN}\s*(?:地|的|内|里)?\s*(?:{_TIMED_ACTION_ZH}|{_TIMED_ACTION_EN})",
    re.IGNORECASE,
)
_PREFILLED_TIMED_GOAL_RE = re.compile(
    rf"^(?:在\s*[A-Za-z0-9][A-Za-z0-9._-]{{0,79}}\s*上\s*)?持续改进\s*{_DURATION_PATTERN}\s*[:：]",
    re.IGNORECASE,
)
_PROJECT_IN_TIMED_RE = re.compile(
    r"(?:(?:在|对|给|让|把|帮|于)\s*([A-Za-z0-9][A-Za-z0-9._-]{0,79})(?:\s*(?:项目|仓库|代码库))?(?:\s*[上里内]))"
    r"|(?:(?:在|对|给|让|把|帮)\s*([A-Za-z0-9][A-Za-z0-9._-]{0,79})\s+(?:项目|仓库|代码库))"
    r"|(?:(?:在|对|给|让)\s*(?:项目|仓库|repo)\s*([A-Za-z0-9][A-Za-z0-9._-]{0,79}))"
    r"|(?:\b(?:on|for)\s+(?:the\s+)?(?:(?:project|repo)\s+)?([A-Za-z0-9][A-Za-z0-9._-]{1,79})\b)",
    re.IGNORECASE,
)

# Hints that make a message worth checking with the optional chat-tier LLM fallback.
_AMBIGUOUS_INTENT_HINT_RE = re.compile(
    r"(?:repo|repository|仓库|项目|代码库|github|迭代|持续改进|持续优化|小时|半小时|hours?)",
    re.IGNORECASE,
)


def _is_clear_negative(text: str) -> bool:
    if _NEGATIVE_INTERROGATIVE_RE.search(text):
        return True
    if _QUESTION_ENDING_RE.search(text):
        return True
    if _PAST_TIME_RE.search(text):
        return True
    if _NEGATION_RE.search(text):
        return True
    if _EN_PAST_VERB_RE.search(text):
        return True
    if _PAST_VERB_LE_RE.search(text) and not _REQUEST_LEAD_RE.search(text):
        return True
    if re.search(r"[吗么]\s*[。！!]?$", text) and not _REQUEST_LEAD_RE.search(text):
        return True
    return False


def _clean_project_candidate(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip().strip("`\"'「『」』.,!?;:。，！？；：")
    if not cleaned:
        return None
    if cleaned.lower() in _STOP_NAME_TOKENS:
        return None
    return cleaned


def _parse_duration_match(match: re.Match[str]) -> tuple[int, int | None]:
    minutes: int | None = None
    if match.group("half"):
        minutes = 30
    elif match.group("num_half") or match.group("num_hours_half"):
        token = match.group("num_half") or match.group("num_hours_half")
        base = int(token) if token.isdigit() else _CN_DIGITS.get(token)
        if base is not None:
            minutes = base * 60 + 30
    elif match.group("hours_num"):
        try:
            hours = float(match.group("hours_num"))
        except ValueError:
            return 0, None
        minutes = int(round(hours * 60))
    elif match.group("hours_cn"):
        val = _CN_DIGITS.get(match.group("hours_cn"))
        if val is not None:
            minutes = val * 60
    elif match.group("mins"):
        try:
            minutes = int(match.group("mins"))
        except ValueError:
            return 0, None
    if minutes is None or minutes <= 0:
        return 0, None
    clamped = max(MIN_DURATION_MINUTES, min(MAX_DURATION_MINUTES, minutes))
    return clamped, minutes if clamped != minutes else None


_FILLER_AND_PUNCT_EDGE_CHARS = r"吧呢啊呀嘛哈\s,，.。:：!！;；、~～"
_LEADING_CONNECTOR_RE = re.compile(
    r"^(?:那么|那|然后|并且|并|就|来帮我|去|(?:to|and)(?=\s|$))\s*",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"[\r\n]+|[，,;；。！!？?：:、]|\.(?=\s|$)")


def _strip_goal_edges(fragment: str, *, strip_connectors: bool = True) -> str:
    text = fragment
    while True:
        prev = text
        text = re.sub(rf"^[{_FILLER_AND_PUNCT_EDGE_CHARS}]+", "", text)
        text = re.sub(rf"[{_FILLER_AND_PUNCT_EDGE_CHARS}]+$", "", text)
        if strip_connectors:
            text = _LEADING_CONNECTOR_RE.sub("", text)
        if text == prev:
            break
    return text.strip()


def _is_word_char(ch: str) -> bool:
    return ch in "_-" or (ch.isalnum() and ord(ch) < 0x2E80)


def _short_goal_title(goal_text: str, max_chars: int = MAX_GOAL_TITLE_CHARS) -> str:
    """Derive a concise title from the first clause of goal_text, <= max_chars."""
    collapsed = " ".join(str(goal_text or "").split())
    if not collapsed:
        return ""
    first_clause = ""
    for part in _CLAUSE_SPLIT_RE.split(collapsed):
        candidate = part.strip(" \t\r\n,，.。:：!！;；、~～")
        if candidate:
            first_clause = candidate
            break
    if not first_clause:
        first_clause = collapsed
    if len(first_clause) <= max_chars:
        return first_clause
    limit = max(1, max_chars - 1)
    cut = limit
    if cut < len(first_clause) and _is_word_char(first_clause[cut - 1]) and _is_word_char(first_clause[cut]):
        while cut > 0 and _is_word_char(first_clause[cut - 1]):
            cut -= 1
    prefix = first_clause[:cut].rstrip(" \t\r\n,，.。:：!！;；、~～-_")
    if not prefix:
        prefix = first_clause[:limit].rstrip()
    return prefix + "…"


def _extract_goal_text(text: str, *, verb_span: tuple[int, int]) -> str:
    """Take the remainder of the sentence after the trigger/duration phrase as goal text."""
    after = text[verb_span[1]:]
    cleaned = _strip_goal_edges(after)
    if cleaned:
        return cleaned
    # If the clause before the trigger holds the goal (e.g. "把首页做好，跑 2 小时").
    before = text[:verb_span[0]]
    before = _PROJECT_IN_TIMED_RE.sub("", before)
    before = _strip_goal_edges(before)
    before = re.sub(r"^\s*(?:帮我|请|你来|给我|麻烦|我想|我要|在|对)+\s*", "", before)
    return _strip_goal_edges(before)


_DESC_FILLER_CLAUSE_RE = re.compile(
    r"(?:^|(?<=[，,;；:：\s]))"
    r"(?:(?:(?:帮我|给我|替我|请你|请|我要|我想)\s*)?在\s*github\s*上|"
    r"可以吗|行吗|好吗|麻烦了|谢谢|呗|"
    r"帮我|给我|替我|请你|请|我要|我想|"
    r"\bcan\s+you\b|\bthank\s+you\b|\bplease\b)"
    r"(?=$|[，,;；:：。!！?？\s])",
    re.IGNORECASE,
)
_DESC_LEADING_FILLER_RE = re.compile(
    r"^(?:麻烦了|谢谢|can\s+you\b|thank\s+you\b|please\b)\s*",
    re.IGNORECASE,
)
_DESC_TRAILING_FILLER_RE = re.compile(
    r"\s*(?:可以吗|行吗|好吗|麻烦了|谢谢|呗|\bthank\s+you|\bplease)$",
    re.IGNORECASE,
)


def _strip_description_fillers(text: str) -> str:
    cleaned = text
    while True:
        prev = cleaned
        cleaned = _DESC_FILLER_CLAUSE_RE.sub("，", cleaned)
        cleaned = re.sub(r"[，,;；]\s*(?:[，,;；]\s*)+", "，", cleaned)
        cleaned = _strip_goal_edges(cleaned)
        cleaned = _DESC_LEADING_FILLER_RE.sub("", cleaned)
        cleaned = _DESC_TRAILING_FILLER_RE.sub("", cleaned)
        cleaned = _strip_goal_edges(cleaned)
        if cleaned == prev:
            return cleaned


def _extract_project_description(
    text: str,
    *,
    project_name: str | None = None,
    create_span: tuple[int, int] | None = None,
) -> str:
    """Extract the 'what to build' description left after removing create/name phrases."""
    raw = (text or "").strip()
    if not raw:
        return ""
    if create_span is not None:
        cleaned = f"{raw[:create_span[0]]}，{raw[create_span[1]:]}"
    else:
        cleaned = raw
        for pattern in (
            _ZH_CREATE_NAMED_BEFORE_NOUN_RE,
            _ZH_CREATE_NAME_BETWEEN_RE,
            _ZH_CREATE_NAMED_AFTER_NOUN_RE,
            _EN_CREATE_RE,
            _ZH_CREATE_PHRASE_RE,
            _EN_CREATE_PHRASE_RE,
        ):
            m = pattern.search(cleaned)
            if m:
                cleaned = f"{cleaned[:m.start()]}，{cleaned[m.end():]}"
                break
    if project_name:
        cleaned = re.sub(
            rf"(?:^|[，,;；:：\s])(?:叫(?:做)?|{_LATER_NAME_INTRO})\s*[`\"'「『]?{re.escape(project_name)}[`\"'」』]?{_CLAUSE_END_RE}",
            "，",
            cleaned,
            flags=re.IGNORECASE,
        )
    cleaned = _EXPLICIT_NAME_PHRASE_RE.sub("，", cleaned)
    cleaned = _CLAUSE_CALL_NAME_RE.sub("，", cleaned)
    cleaned = _strip_description_fillers(cleaned)
    if len(cleaned) < 2 or not any(ch.isalnum() for ch in cleaned):
        return ""
    if len(cleaned) > MAX_PROJECT_DESCRIPTION_CHARS:
        cleaned = cleaned[:MAX_PROJECT_DESCRIPTION_CHARS].rstrip()
    return cleaned


def _is_standalone_zh_create(text: str, match: re.Match[str]) -> bool:
    return bool(
        _ZH_BARE_CREATE_BEFORE_RE.search(text[:match.start()])
        and _ZH_BARE_CREATE_AFTER_RE.match(text[match.end():])
    )


def _extract_later_project_name(tail: str) -> str | None:
    """Find an explicit ASCII project name in a later clause of a create message."""
    if not tail:
        return None
    for pattern in (_EXPLICIT_NAME_PHRASE_RE, _CLAUSE_CALL_NAME_RE):
        for match in pattern.finditer(tail):
            candidate = _clean_project_candidate(match.group(1))
            if candidate and _ASCII_NAME_RE.fullmatch(candidate):
                return candidate
    return None


def _build_timed_goal_intent(
    raw: str,
    timed_match: re.Match[str],
    *,
    mentions_github: bool,
) -> Intent | None:
    clamped_dur, orig_dur = _parse_duration_match(timed_match)
    if clamped_dur <= 0:
        return None
    proj_name: str | None = None
    for proj_match in _PROJECT_IN_TIMED_RE.finditer(raw):
        for grp in proj_match.groups():
            cand = _clean_project_candidate(grp)
            if cand and not re.fullmatch(r"\d+(?:\.\d+)?(?:h|hrs?|hours?|m|mins?|minutes?)", cand, re.I):
                proj_name = cand
                break
        if proj_name:
            break
    goal_text = _extract_goal_text(raw, verb_span=timed_match.span())
    return Intent(
        kind="start_timed_goal",
        project_name=proj_name,
        duration_minutes=clamped_dur,
        original_duration_minutes=orig_dur,
        goal_text=goal_text,
        mentions_github=mentions_github,
    )


def detect_intent(text: str) -> Intent | None:
    """Deterministically detect ``create_project`` or ``start_timed_goal`` from user text."""
    raw = (text or "").strip()
    if not raw or raw.startswith("/"):
        return None
    if _is_clear_negative(raw):
        return None

    mentions_github = bool(_GITHUB_RE.search(raw))

    # 0. Prefilled timed-goal sentences must round-trip even when the goal text mentions creating projects.
    prefill_match = _PREFILLED_TIMED_GOAL_RE.match(raw)
    if prefill_match:
        intent = _build_timed_goal_intent(raw, prefill_match, mentions_github=mentions_github)
        if intent is not None:
            return intent

    # 1. create_project checks (prioritized before generic verbs).
    for pattern in (
        _ZH_CREATE_NAMED_BEFORE_NOUN_RE,
        _ZH_CREATE_NAME_BETWEEN_RE,
        _ZH_CREATE_NAMED_AFTER_NOUN_RE,
        _EN_CREATE_RE,
    ):
        is_zh = pattern is not _EN_CREATE_RE
        for m in pattern.finditer(raw):
            candidate: str | None = None
            for grp in m.groups():
                candidate = _clean_project_candidate(grp)
                if candidate:
                    break
            if is_zh and candidate is None and not _is_standalone_zh_create(raw, m):
                continue
            if candidate is None:
                candidate = _extract_later_project_name(raw[m.end():])
            return Intent(
                kind="create_project",
                project_name=candidate,
                duration_minutes=None,
                goal_text=_extract_project_description(
                    raw,
                    project_name=candidate,
                    create_span=m.span(),
                ),
                mentions_github=mentions_github,
            )

    # 2. start_timed_goal checks (requires BOTH action verb and duration).
    timed_match = _TIMED_VERB_DURATION_RE.search(raw) or _DURATION_VERB_RE.search(raw)
    if timed_match:
        return _build_timed_goal_intent(raw, timed_match, mentions_github=mentions_github)

    return None


_STATUS_PROGRESS_ZH_RE = re.compile(r"进度|做到哪|做得怎么样|怎么样了|跑得怎么样|还剩多久|做完了吗|跑完了吗|结果怎么样|现在什么情况")
_STATUS_PROGRESS_EN_RE = re.compile(r"\bstatus\b|\bprogress\b|how is .+ going", re.IGNORECASE)
_STATUS_STOP_ZH_RE = re.compile(r"先停一下|停一下|停掉|停止|暂停|别跑了|不用跑了")
_STATUS_STOP_EN_RE = re.compile(r"^\s*(?:stop|pause)\b", re.IGNORECASE)
_STATUS_HOWTO_ZH_RE = re.compile(r"^(?:怎么|如何|为什么|什么是)|什么区别|是什么意思")
# Progress-only negation: "我不想问进度" is declining the question, not asking it.
_STATUS_PROGRESS_NEGATION_RE = re.compile(r"不想|不用问|不要|别问|没问")


def detect_status_intent(text: str) -> str | None:
    """Deterministically detect a status query ("progress") or a stop request ("stop").

    Returns ``None`` for anything that is not clearly a short, present-tense
    status/stop utterance — long sentences, how-to/definition questions, past
    time references, negations, and slash commands all fall through.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    if len(raw) > 40:
        return None
    if raw.startswith("/"):
        return None
    if _STATUS_HOWTO_ZH_RE.search(raw):
        return None
    if _PAST_TIME_RE.search(raw):
        return None
    # Stop phrases are checked first: 「别跑了」/「不用跑了」 look like negations but
    # are imperative stop requests, so they must survive the negation guards below.
    if _STATUS_STOP_ZH_RE.search(raw) or _STATUS_STOP_EN_RE.search(raw):
        return "stop"

    if _NEGATION_RE.search(raw):
        return None

    if _STATUS_PROGRESS_NEGATION_RE.search(raw):
        return None

    if _STATUS_PROGRESS_ZH_RE.search(raw) or _STATUS_PROGRESS_EN_RE.search(raw):
        return "progress"
    return None


_RUNNING_ACTIVITY_QUESTION_RE = re.compile(
    r"^(?:你在干嘛|在忙什么|你在做什么|现在在跑什么)[?？!！。，,、~～….\s]*$"
)


def is_activity_question(text: str) -> bool:
    """Return True when the whole message asks what is currently running/being done."""
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_RUNNING_ACTIVITY_QUESTION_RE.fullmatch(raw))


_SCHEDULE_SYSTEM_TERM_RE = re.compile(
    r"服务器|系统|\bsystemd\b|\bcron\b|\btimers?\b",
    re.IGNORECASE,
)
_SCHEDULE_LIST_TARGET = r"(?:定时任务|提醒)(?:[和及与、](?:定时任务|提醒))?"
_SCHEDULE_LIST_QUESTION_RE = re.compile(
    rf"^(?:"
    rf"(?:现在)?(?:我)?(?:现在)?(?:都)?(?:还)?有哪些{_SCHEDULE_LIST_TARGET}"
    rf"|(?:现在)?(?:我)?(?:现在)?(?:还)?有(?:没有)?{_SCHEDULE_LIST_TARGET}"
    rf"|(?:现在)?列出(?:我的)?{_SCHEDULE_LIST_TARGET}"
    rf")(?:吗)?[?？!！。，,、~～….\s]*$"
)


def is_schedule_list_question(text: str) -> bool:
    """Return True when the whole message asks to list Conveyor's routines/reminders."""
    raw = (text or "").strip()
    if not raw or raw.startswith("/"):
        return False
    if _SCHEDULE_SYSTEM_TERM_RE.search(raw):
        return False
    return bool(_SCHEDULE_LIST_QUESTION_RE.fullmatch(raw))
