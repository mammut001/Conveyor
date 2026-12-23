"""handlers/chat_answer.py — answer checks for the chat tier."""
from __future__ import annotations

import re
from dataclasses import dataclass

ESCALATE_TOKEN = "[[ESCALATE]]"
SEARCH_TOKEN = "[[SEARCH:"
MAX_SEARCH_QUERY_CHARS = 200

DEEP_HINT = "发 /deep 让 Codex 深入查证。"

_CONFIDENCE_RE = re.compile(r"\[\[\s*CONFIDENCE\s*:\s*(high|medium|low)\s*\]\]", re.IGNORECASE)
_CONTROL_RE = re.compile(
    r"\[\[\s*(?:CONFIDENCE\s*:[^\]]*|ESCALATE|SEARCH\s*:[^\]]*)\s*\]\]", re.IGNORECASE,
)
_ESCALATE_RE = re.compile(r"\[\[\s*ESCALATE\s*\]\]", re.IGNORECASE)
_SEARCH_RE = re.compile(r"^\[\[\s*SEARCH\s*:\s*([^\]\n]+?)\s*\]\]", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"'）)\]】]+")
_URL_TRAIL = ".,;:!?。，；：！？"


# ---- output checks ---------------------------------------------------------


def _clean_url(url: str) -> str:
    return url.rstrip(_URL_TRAIL)


def extract_urls(text: str) -> set[str]:
    return {_clean_url(u) for u in _URL_RE.findall(text or "")}


def _allowed(url: str, allowed: set[str]) -> bool:
    norm = url.rstrip("/")
    return any(norm == a.rstrip("/") or norm.startswith(a.rstrip("/") + "/") for a in allowed)


@dataclass(frozen=True)
class Checked:
    body: str
    confidence: str  # high|medium|low|unknown
    removed_links: int
    escalate: bool
    reason: str = ""


def check_answer(raw: str, allowed_urls: set[str]) -> Checked:
    """Parse control tokens and drop links the model could not have seen."""
    text = (raw or "").strip()
    escalation = _ESCALATE_RE.match(text)
    if escalation:
        reason = text[escalation.end():].strip().splitlines()[0:1]
        return Checked("", "unknown", 0, True, (reason[0] if reason else "")[:200])
    found = _CONFIDENCE_RE.findall(text)
    confidence = found[-1].lower() if found else "unknown"
    body = _CONTROL_RE.sub("", text).strip()
    removed = 0

    def _swap(match: re.Match[str]) -> str:
        nonlocal removed
        url = match.group(0)
        clean = _clean_url(url)
        if _allowed(clean, allowed_urls):
            return url
        removed += 1
        return "(链接已移除)" + url[len(clean):]

    body = _URL_RE.sub(_swap, body)
    return Checked(body, confidence, removed, False)


def parse_search(raw: str) -> str | None:
    """The query of a leading ``[[SEARCH: …]]`` request, else None."""
    m = _SEARCH_RE.match((raw or "").strip())
    if not m:
        return None
    query = " ".join(m.group(1).split())[:MAX_SEARCH_QUERY_CHARS]
    return query or None


def _held_back(head: str) -> bool:
    """While streaming: could ``head`` still turn into a control-only reply
    (escalation or search request)? Then show nothing yet."""
    head = "".join(head.split())  # the parser tolerates spaces inside the token
    for token in (ESCALATE_TOKEN, SEARCH_TOKEN):
        if token.upper().startswith(head.upper()) or head.upper().startswith(token.upper()):
            return True
    return False


def visible_partial(buf: str) -> str:
    """Streaming view: hide control tokens, including a half-written one."""
    text = _CONTROL_RE.sub("", buf)
    cut = text.rfind("[[")
    if cut != -1 and "]]" not in text[cut:]:
        text = text[:cut]
    return text.strip()


def finalize(checked: Checked, *, time_sensitive_unverified: bool, deep: str = DEEP_HINT) -> str:
    notes: list[str] = []
    if checked.removed_links:
        notes.append(f"⚠️ 已移除 {checked.removed_links} 个无法核实来源的链接。")
    if checked.confidence == "low":
        notes.append("⚠️ 把握不大，别直接当真。" + deep)
    elif time_sensitive_unverified:
        notes.append("ℹ️ 未联网核实，信息可能过时。" + deep)
    return checked.body + ("\n\n" + "\n".join(notes) if notes else "")
