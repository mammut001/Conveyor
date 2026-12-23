"""Prompt preview cache and helper for queued jobs."""
from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from typing import Any

from conveyor.core.redaction import redact_text, truncate

# Digests only: the raw prompt is never stored. Values are the redacted preview.
_PREVIEW_CACHE: OrderedDict[bytes, str] = OrderedDict()
_PREVIEW_CACHE_LOCK = threading.Lock()
_PREVIEW_CACHE_MAX = 2048


def _prompt_preview(prompt: Any) -> str:
    """truncate(redact_text(prompt or ""), 500), memoized for str prompts."""
    if not isinstance(prompt, str):
        return truncate(redact_text(prompt or ""), 500)
    key = hashlib.sha256(prompt.encode("utf-8", "surrogatepass")).digest()
    with _PREVIEW_CACHE_LOCK:
        cached = _PREVIEW_CACHE.get(key)
        if cached is not None:
            _PREVIEW_CACHE.move_to_end(key)
            return cached
    preview = truncate(redact_text(prompt or ""), 500)
    with _PREVIEW_CACHE_LOCK:
        _PREVIEW_CACHE[key] = preview
        _PREVIEW_CACHE.move_to_end(key)
        while len(_PREVIEW_CACHE) > _PREVIEW_CACHE_MAX:
            _PREVIEW_CACHE.popitem(last=False)
    return preview
