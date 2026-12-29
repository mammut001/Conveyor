"""Fact text rules and search terms for long-term memory."""
from __future__ import annotations

import re
from dataclasses import dataclass

from conveyor.core.redaction import redact_text
from conveyor.core.search_terms import (  # noqa: F401 - imported from here by long_term_memory
    _CJK_RE, _CJK_STOP, _MAX_TERMS, _STOPWORDS, search_terms,
)

# One self-contained sentence.
FACT_MAX_CHARS = 280

_SENTENCE_BREAK = re.compile(r"[。！？!?]|[.]\s")
_REMEMBER_RE = re.compile(
    r"^\s*(?:please\s+)?(?:remember|记住|请记住|帮我记住)"
    r"(?:\s+that|\s+一下)?\s*[:：]?\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_FORGET_RE = re.compile(
    r"^\s*(?:please\s+)?(?:forget|忘掉|忘记|请忘掉|请忘记|帮我忘掉|帮我忘记|别再记住)"
    r"(?:\s+that|\s+一下)?\s*[:：]?\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_ID_RE = re.compile(r"^#?(\d+)$")
# Natural-language credentials redact_text does not catch ("我的密码是 Hunter2x").
_CREDENTIAL_WORD_RE = re.compile(
    r"(?i)(密码|口令|密钥|私钥|验证码|\b(?:password|passwd|passcode|passphrase|api[\s_-]?key|"
    r"secret|token|private[\s_-]?key|pin(?:\s*code)?)\b)"
)
_CREDENTIAL_VALUE_RE = re.compile(r"(?=[^\s，。,:：]*\d)(?=[^\s，。,:：]*[A-Za-z])[A-Za-z0-9!@#$%^&*_+=./~-]{6,}|\b\d{4,}\b")


def _looks_like_credential(fact: str) -> bool:
    """A credential word plus a password-like value (letters+digits, or a PIN)."""
    m = _CREDENTIAL_WORD_RE.search(fact)
    return bool(m and _CREDENTIAL_VALUE_RE.search(fact[m.end():]))


@dataclass(frozen=True)
class Screened:
    arg: str
    error: str = ""


def normalize_fact(text: str) -> str:
    """One self-contained sentence, or ValueError with an operator-facing reason.

    Secrets are refused (not stored in redacted form).
    """
    fact = " ".join((text or "").split())
    if not fact:
        return _fail("用法: memory.remember <一句话事实>")
    if redact_text(fact) != fact or _looks_like_credential(fact):
        return _fail("不能记住密钥、密码或访问令牌。")
    body = fact.rstrip("。！？!?…. ")
    if _SENTENCE_BREAK.search(body):
        return _fail("一次只记住一句话。请把事实收成一个句子再试。")
    if len(fact) > FACT_MAX_CHARS:
        return _fail(f"这句话太长了（最多 {FACT_MAX_CHARS} 字）。")
    return fact


def _fail(message: str) -> str:
    raise ValueError(message)


def screen_write_arg(tool_name: str, arg: str) -> Screened:
    """Validate a write before it is copied into a pending approval."""
    if tool_name == "memory.remember":
        try:
            return Screened(normalize_fact(arg))
        except ValueError as exc:
            return Screened("", str(exc))
    if tool_name == "memory.forget":
        text = " ".join((arg or "").split())
        if not text:
            return Screened("", "用法: memory.forget <#id 或要忘掉的那句话>")
        if redact_text(text) != text:
            return Screened("", "不能把密钥、密码或访问令牌放进记忆操作。")
        if len(text) > FACT_MAX_CHARS:
            return Screened("", f"太长了（最多 {FACT_MAX_CHARS} 字）。用 #id 删除。")
        return Screened(text)
    return Screened(arg or "")


def classify_explicit(text: str) -> tuple[str, str] | None:
    """A deliberate 'remember this' / 'forget this' utterance, else None.

    ``记一下`` / ``/memo`` stay on the daily journal. This only matches an
    explicit remember or forget of one fact.
    """
    raw = text or ""
    forget = _FORGET_RE.match(raw)
    if forget:
        return "memory.forget", forget.group(1).strip()
    remember = _REMEMBER_RE.match(raw)
    if remember:
        return "memory.remember", remember.group(1).strip()
    return None
