from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

from .models import (
    MAX_EVIDENCE_OUTPUT_CHARS,
)
from .snapshot import (
    _sha256,
)
from .store import (
    _evidence_root,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Evidence persistence (redacted; never store raw prompts/secrets in argv)
# ---------------------------------------------------------------------------

_PROMPT_VALUE_FLAGS = frozenset({"--print", "--prompt", "--prompt-interactive"})
_SCHEMA_VALUE_FLAGS = frozenset({"--json-schema"})
_SECRET_FLAG_RE = re.compile(r"(?:key|token|secret|password|auth|credential|settings)", re.IGNORECASE)


def _prompt_digest_placeholder(text: str) -> str:
    encoded = text.encode("utf-8", "replace")
    return f"<prompt:sha256={_sha256(encoded)[:16]}:bytes={len(encoded)}>"


def _sanitize_argv_for_evidence(cmd: list[str], *, prompt: str = "") -> list[str]:
    """Strip full prompts, inline JSON schemas, and secret-bearing arguments from argv."""
    sanitized: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        arg = str(cmd[i])
        low = arg.lower()
        if "=" in arg:
            flag, val = arg.split("=", 1)
            flag_low = flag.lower()
            if flag_low in _PROMPT_VALUE_FLAGS or (prompt and val == prompt):
                sanitized.append(f"{flag}={_prompt_digest_placeholder(val)}")
                i += 1
                continue
            if flag_low in _SCHEMA_VALUE_FLAGS:
                sanitized.append(f"{flag}=<schema:sha256={_sha256(val.encode('utf-8'))[:16]}>")
                i += 1
                continue
            if _SECRET_FLAG_RE.search(flag_low):
                sanitized.append(f"{flag}=<redacted>")
                i += 1
                continue
        if low in _PROMPT_VALUE_FLAGS and i + 1 < n:
            sanitized.append(arg)
            sanitized.append(_prompt_digest_placeholder(str(cmd[i + 1])))
            i += 2
            continue
        if low in ("-p",) and i + 1 < n and prompt and str(cmd[i + 1]) == prompt:
            sanitized.append(arg)
            sanitized.append(_prompt_digest_placeholder(str(cmd[i + 1])))
            i += 2
            continue
        if low in _SCHEMA_VALUE_FLAGS and i + 1 < n:
            val = str(cmd[i + 1])
            sanitized.append(arg)
            sanitized.append(f"<schema:sha256={_sha256(val.encode('utf-8'))[:16]}>")
            i += 2
            continue
        if low.startswith("-") and _SECRET_FLAG_RE.search(low) and i + 1 < n and not str(cmd[i + 1]).startswith("-"):
            sanitized.append(arg)
            sanitized.append("<redacted>")
            i += 2
            continue
        if prompt and len(prompt) > 0 and arg == prompt:
            sanitized.append(_prompt_digest_placeholder(arg))
        else:
            sanitized.append(redact_text(truncate(arg, 512)))
        i += 1
    return sanitized


def _redact_record(record: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in record.items():
        if isinstance(value, str):
            out[key] = redact_text(truncate(value, MAX_EVIDENCE_OUTPUT_CHARS))
        elif isinstance(value, (int, float, bool)) or value is None:
            out[key] = value
        elif isinstance(value, (list, dict)):
            out[key] = json.loads(redact_text(truncate(json.dumps(value, ensure_ascii=False),
                                                       MAX_EVIDENCE_OUTPUT_CHARS)) or "{}")
        else:
            out[key] = str(value)
    return out


def write_evidence(settings: Any, task_id: str, execution_id: str, record: dict[str, Any],
                   result_excerpt: str) -> tuple[str, str]:
    """Persist redacted execution record and output excerpt durably.

    Raises ``OSError`` on persistence failure so callers never claim execution
    succeeded without durable evidence.
    """
    bucket = str(task_id).strip() if task_id and str(task_id).strip() else "_adhoc"
    if "/" in bucket or "\\" in bucket or bucket in (".", ".."):
        raise OSError(f"invalid evidence task bucket: {task_id!r}")
    root = _evidence_root(settings) / bucket
    root.mkdir(parents=True, exist_ok=True)
    evidence_path = str(root / f"{execution_id}.json")
    result_path = str(root / f"{execution_id}.result.txt")
    root.joinpath(f"{execution_id}.result.txt").write_text(
        redact_text(truncate(str(result_excerpt), MAX_EVIDENCE_OUTPUT_CHARS)),
        encoding="utf-8",
    )
    _evidence_write(record, evidence_path)
    _evidence_write(record, evidence_path.replace(".json", ".evidence.json"))
    return result_path, evidence_path


def _evidence_write(record: dict[str, Any], path: str) -> None:
    payload = json.dumps(_redact_record(record), ensure_ascii=False, indent=2, default=str)
    Path(path).write_text(payload, encoding="utf-8")
