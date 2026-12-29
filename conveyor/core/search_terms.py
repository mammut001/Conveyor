"""Split a search query into terms that also work for Chinese text."""
from __future__ import annotations

import re

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
_STOPWORDS = frozenset(
    "the and for are was were what who whom whose which when where why how you your yours "
    "with this that these those have has had not but from into about can could would should "
    "will does did its our out any all get got let please tell me my mine is am do".split()
)
_CJK_STOP = frozenset("什么 怎么 是不 我的 你的 一下 哪个 哪里 多少 吗 呢 吧 的 了 是 我 你 他 她 它".split())
_MAX_TERMS = 32


def search_terms(query: str) -> list[str]:
    """Terms for substring search that also work for Chinese.

    Chinese has no spaces, so "我的猫叫什么名字" would never be a substring of a
    stored fact. CJK runs become overlapping 2-char grams (minus filler like
    什么/我的); Latin words are kept whole minus stopwords.
    """
    terms: list[str] = []
    for token in re.split(r"[^\w]+", query or ""):
        if not token:
            continue
        pos = 0
        for m in _CJK_RE.finditer(token):
            latin = token[pos:m.start()]
            if latin:
                terms.append(latin.lower())
            run = m.group(0)
            if len(run) <= 2:
                terms.append(run)
            else:
                terms.extend(run[i:i + 2] for i in range(len(run) - 1))
            pos = m.end()
        if token[pos:]:
            terms.append(token[pos:].lower())
    out: list[str] = []
    for t in terms:
        if _CJK_RE.fullmatch(t):
            if t in _CJK_STOP or len(t) < 2:
                continue
        elif t in _STOPWORDS or len(t) < 2:
            continue
        if t not in out:
            out.append(t)
    return out[:_MAX_TERMS]
