"""Goal classification for the desktop computer planner."""
from __future__ import annotations

import re


def is_observe_only_goal(goal: str) -> bool:
    """True only for goals that explicitly require read-only observation."""
    text = (goal or "").strip().lower()
    if not text:
        return False
    asks_observe = any(token in text for token in ("observe", "观察", "看一下", "查看"))
    forbids_mutation = any(
        token in text
        for token in (
            "不要点击", "严禁点击", "禁止点击", "不要输入", "严禁输入",
            "只观察", "仅观察", "observe only", "only observe",
            "do not click", "don't click", "without clicking",
            "do not type", "without typing",
        )
    )
    if not (asks_observe and forbids_mutation):
        return False
    # Remove explicit prohibition clauses, then reject any remaining positive
    # action clause (for example: "不要输入，然后点击 1").
    remaining = re.sub(
        r"(?:不要|严禁|禁止|不)(?:(?:点击|输入|滚动|按下|快捷键|、|，|或|和|\s))+",
        "",
        text,
    )
    remaining = re.sub(
        r"(?:do\s+not|don't|without)\s+"
        r"(?:click(?:ing)?|typ(?:e|ing)|scroll(?:ing)?|press(?:ing)?|hotkey)"
        r"(?:\s*(?:,|or|and)\s*"
        r"(?:click(?:ing)?|typ(?:e|ing)|scroll(?:ing)?|press(?:ing)?|hotkey))*",
        "",
        remaining,
    )
    return re.search(
        r"(?:点击|输入|滚动|按下)|\b(?:click|type|scroll|hotkey|press)\b",
        remaining,
    ) is None


def maybe_observe_only_action(
    *,
    goal: str,
    trajectory: list[dict],
) -> dict | None:
    """Deterministic observe -> done policy for explicit read-only goals."""
    if not is_observe_only_goal(goal):
        return None
    observed = any(
        isinstance(entry, dict)
        and entry.get("action_type") == "observe"
        and entry.get("result_ok", True)
        for entry in (trajectory or [])
    )
    if observed:
        return {"action": "done", "summary": "read-only observation completed"}
    return {"action": "observe"}


# A dot joins a domain ("finder.com", "gmail.com"), so those letters are not
# an app name. Schemes and www. are the same kind of token.
_URL_OR_SCHEME = re.compile(
    r"https?://[^\s\u4e00-\u9fff，。,；;]+"
    r"|www\.[^\s\u4e00-\u9fff，。,；;]+",
    re.IGNORECASE,
)
# "Notes.app" is a bundle, not a domain, and "Safari.go to" is a sentence
# that runs on, so only a real top-level suffix makes a dotted token a link.
_TLDS = frozenset({
    "com", "org", "net", "edu", "gov", "io", "dev", "ai", "co", "me",
    "info", "xyz", "cn", "uk", "de", "jp", "fr", "ru", "us", "tv",
})
_DOTTED = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+",
)
_BUNDLE_SUFFIX = re.compile(r"(?<=[A-Za-z0-9])\.app(?![A-Za-z0-9])", re.IGNORECASE)
_APP_NAMES = (
    "calculator", "safari", "chrome", "google chrome", "firefox",
    "finder", "notes", "textedit", "calendar", "mail", "slack",
    "chatgpt", "preview", "music", "apple music", "spotify",
)
# These names are also ordinary English words. "release notes" is not the
# Notes app; "打开Notes" and "open Notes" are.
_PLAIN_APP_WORDS = frozenset({
    "finder", "notes", "calendar", "mail", "preview", "music",
})
# A lower-case plain name after another lower-case word is the ordinary
# phrase ("new mail") unless that word acts on the app ("open mail").
_APP_LEAD_WORDS = frozenset({
    "a", "an", "the", "app", "application", "my", "your", "current",
    "open", "launch", "start", "run", "quit", "close", "observe", "search",
    "use", "using", "check", "read", "show", "focus", "switch", "play",
    "please", "in", "on", "to", "with", "and", "or", "via", "from",
    "into", "up", "for",
})


def _mask_links(text: str) -> str:
    """Blank out links and bundle suffixes so their letters are not names."""
    text = _BUNDLE_SUFFIX.sub("", text)
    text = _URL_OR_SCHEME.sub(" ", text)

    def mask_domain(match: re.Match[str]) -> str:
        suffix = match.group(0).rsplit(".", 1)[-1].lower()
        return " " if suffix in _TLDS else match.group(0)

    return _DOTTED.sub(mask_domain, text)


def _app_label(app: str) -> str:
    if app == "textedit":
        return "TextEdit"
    return app.title()


def infer_target_app(goal: str) -> str | None:
    """Infer only an explicitly named common desktop app from a goal.

    The name has to be a whole Latin word, not a piece of a longer word
    ("musical") and not a piece of a URL or domain ("gmail.com",
    "finder.com"). Chinese text around the name still counts ("打开Notes").
    """
    raw = goal or ""
    if "计算器" in raw:
        return "Calculator"
    masked = _mask_links(raw)
    for app in sorted(_APP_NAMES, key=len, reverse=True):
        pattern = re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(app)}(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        for match in pattern.finditer(masked):
            if app in _PLAIN_APP_WORDS and not _names_the_app(masked, match):
                continue
            return _app_label(app)
    return None


def _names_the_app(text: str, match: re.Match[str]) -> bool:
    """True unless a plain app word is only part of an ordinary phrase."""
    word = match.group(0)
    lead = re.search(r"([A-Za-z0-9]+)\s*$", text[:match.start()])
    if lead is None:
        return True
    if lead.group(1).lower() in _APP_LEAD_WORDS:
        return True
    # "open Notes" and "Search Notes" name the app; "release notes" and
    # "new mail" are the ordinary phrase the tightening meant to reject.
    return word[:1].isupper()


def goal_needs_loaded_page(goal: str) -> bool:
    """True when success requires leaving the browser's initial blank page.

    The loop only uses this with a window title the desktop already reported.
    It does not read pixels or decide whether a forecast is correct.
    """
    text = (goal or "").lower()
    return any(word in text for word in (
        "webpage", "website", "weather", "http://", "https://",
        "网页", "网站", "天气",
    ))


def goal_needs_browser(goal: str) -> bool:
    """Recognize desktop goals whose first useful surface is a browser.

    Only used for a fixed browser bootstrap, not for URL inference, shell
    commands, or changing the user's selected desktop.
    """
    text = (goal or "").lower()
    return any(word in text for word in (
        "browser", "firefox", "chromium", "chrome", "safari", "webpage", "website",
        "weather", "浏览器", "网页", "网站", "天气",
    ))


# The digit is one key, not the start of 12 and not "3 times". The bare
# 点击|点|按 form is a key only at the end of a clause or before a key noun;
# "点击3次刷新", "按3次 Tab" and "点击 3 月" are counts and dates.
_DIGIT_CLICK = re.compile(
    r"点击数字\s*([0-9])(?![0-9])"
    r"|点\s*数字\s*([0-9])(?![0-9])"
    r"|(?:点击|点|按)\s*([0-9])(?![0-9])"
    r"(?=\s*(?:$|[，,。.、；;！!？?]|然后|并|接着|完成|键|按钮|按键))"
    r"|click\s+(?:the\s+)?(?:digit\s+|number\s+)?([0-9])(?![0-9])"
    r"|press\s+(?:the\s+)?(?:digit\s+|number\s+)?([0-9])(?![0-9])",
    re.IGNORECASE,
)
# Opening the Calculator first is part of the same simple goal.
_OPEN_CALCULATOR_FIRST = re.compile(
    r"^(?:(?:打开|启动|切换到)\s*计算器"
    r"|(?:open|launch|start|switch\s+to)\s+(?:the\s+)?calculator\b)"
    r"[\s,，]*(?:(?:并|然后|再|and\s+then|and|then)[\s,，]*)?",
    re.IGNORECASE,
)
# "按钮"/"按键" name the key just clicked, and a negated clause forbids
# other actions, so neither is a second instruction.
_KEY_NOUN = re.compile(r"按钮|按键|键")
_NEGATED_CLAUSE = re.compile(
    r"(?:不要|严禁|禁止|别|勿)\s*(?:再|去)?\s*"
    r"(?:(?:点击|点|按|输入|键入|滚动|打开|碰)\s*)?"
    r"(?:其他|其它|别的|任何)?\s*"
    r"(?:按钮|按键|键|东西|地方|内容|元素|窗口|链接)?"
    r"(?=\s*(?:$|[，,。.、；;！!？?]|然后|并|接着|完成))"
    r"|(?:\bdo\s+not|\bdon't|\bwithout)\s+"
    r"(?:click(?:ing)?|press(?:ing)?|tap(?:ping)?)"
    r"(?:\s+(?:on\s+)?(?:anything(?:\s+else)?|any\s+other\s+\w+"
    r"|other\s+\w+))?"
    r"(?=\s*(?:$|[,.!?]|then|and\s+done))",
    re.IGNORECASE,
)
# Anything left after the one click is a second instruction.
_EXTRA_DIGIT_GOAL = re.compile(
    r"点击|输入|键入|滚动|打开|加号|减号|乘号|除号|等号|[点按]"
    r"|\b(?:times|plus|minus|add|equals|type|click|press|tap|scroll|open|enter)\b",
    re.IGNORECASE,
)


def extract_single_digit_click_goal(goal: str) -> str | None:
    """Return the digit only when the whole goal is to click that one digit."""
    g = _OPEN_CALCULATOR_FIRST.sub("", (goal or "").strip(), count=1)
    if not g:
        return None
    found: list[str] = []
    spans: list[tuple[int, int]] = []
    for match in _DIGIT_CLICK.finditer(g):
        digit = next(group for group in match.groups() if group is not None)
        found.append(digit)
        spans.append(match.span())
    unique = list(dict.fromkeys(found))
    if len(unique) != 1:
        return None
    # "12" and "点击 1 然后点击 2" are not a single key.
    if re.findall(r"[0-9]+", g) != [unique[0]]:
        return None
    rest = g
    for start, end in reversed(spans):
        rest = rest[:start] + " " + rest[end:]
    rest = _NEGATED_CLAUSE.sub(" ", rest)
    rest = _KEY_NOUN.sub(" ", rest)
    rest = re.sub(r"(?:然后|并|接着)?完成", " ", rest)
    rest = re.sub(
        r"\b(?:and\s+then|then|and)\s+(?:done|finish|complete|stop)\b",
        " ",
        rest,
        flags=re.IGNORECASE,
    )
    rest = re.sub(r"\b(?:done|finish|complete)\b", " ", rest, flags=re.IGNORECASE)
    if _EXTRA_DIGIT_GOAL.search(rest):
        return None
    return unique[0]
