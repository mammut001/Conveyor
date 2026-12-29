"""Worker pool state file and quota-failure classification."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock
    fcntl = None

from conveyor.core.env_fields import read_text
from conveyor.core.workers_catalog import CATALOG, _CATALOG_BY_ID

logger = logging.getLogger("conveyor.workers")


SWITCH_LOG_LIMIT = 20


DEFAULT_COOLING_SECONDS = 45 * 60

# Only clear evidence of a quota failure counts. A bare "429" sits inside line
# numbers and test names, and a bare "quota" inside file names such as
# tests/test_quota.py, so either one alone would cool a healthy worker.
# The wordings are the ones the worker CLIs really print: agy ("You've reached
# your quota limit. Resets ...", "You have exhausted your quota on this model."),
# Claude Code ("Request rejected (429)"), OpenAI-style providers
# ("429 You exceeded your current quota", "insufficient_quota").
QUOTA_PATTERN = re.compile(
    r"RESOURCE_EXHAUSTED"
    r"|(?:exceeded|exhausted|reached|out of)\b[^.\n]{0,40}\bquota\b(?!\.py)"
    r"|quota\s+(?:limit|exceeded|exhausted|reached)"
    r"|insufficient[_\s-]quota"
    # "rate limit" as words, or the snake_case error code; a file name such as
    # tests/test_rate_limit.py is neither.
    r"|(?<![\w])rate[\s-]+limit"
    r"|(?<![\w])rate_(?:limit_(?:error|exceeded)|limited)\b"
    r"|usage\s+limit"
    r"|credit\s+balance"
    r"|额度已用完"
    r"|(?:HTTP(?:/[\d.]+)?|status(?:\s+code)?|error(?:\s+code)?|code)\s*[:=]?\s*429\b"
    r"|\(429\)"
    r"|\b429\s+(?:status\s+code|Too\s+Many\s+Requests|You\s+exceeded|high\s+demand)",
    re.IGNORECASE,
)
RESET_IN_PATTERN = re.compile(
    r"resets?\s+in\s+([0-9dhms\s]+)",
    re.IGNORECASE,
)


def parse_reset_seconds(text: str) -> int | None:
    match = RESET_IN_PATTERN.search(text)
    if not match:
        return None
    raw = match.group(1).strip()
    days = re.search(r"(\d+)\s*d", raw, re.IGNORECASE)
    hours = re.search(r"(\d+)\s*h", raw, re.IGNORECASE)
    minutes = re.search(r"(\d+)\s*m", raw, re.IGNORECASE)
    seconds = re.search(r"(\d+)\s*s", raw, re.IGNORECASE)

    total = 0
    if days:
        total += int(days.group(1)) * 86400
    if hours:
        total += int(hours.group(1)) * 3600
    if minutes:
        total += int(minutes.group(1)) * 60
    if seconds:
        total += int(seconds.group(1))

    return total if total > 0 else None


def classify_failure(text: str) -> tuple[str, int] | None:
    raw = str(text or "")
    is_quota = bool(QUOTA_PATTERN.search(raw))
    parsed_seconds = parse_reset_seconds(raw)

    if not is_quota and parsed_seconds is None:
        return None

    reset_seconds = parsed_seconds if parsed_seconds is not None else DEFAULT_COOLING_SECONDS
    return ("quota", reset_seconds)


def get_state_path(settings: Any) -> Path:
    root = getattr(settings, "codex_memory_root", None)
    if not root:
        root = Path(read_text("CODEX_MEMORY_ROOT", default="~/.codex")).expanduser()
    return Path(root) / "state" / "workers.json"


# One lock for every read-modify-write of workers.json in this process.
_state_lock = threading.RLock()
# Per-thread open lock fds, so a nested take reuses the outer flock.
_lock_fds = threading.local()


@contextmanager
def workers_state_lock(settings: Any) -> Iterator[None]:
    """Hold the in-process lock and a flock on the neighbouring lock file.

    Several services share workers.json, so the flock covers them and the
    RLock covers the threads here. Nested takes reuse the same fd: a second
    flock on another fd of the same file would block this very thread. Never
    run a subprocess while holding it.
    """
    state_path = get_state_path(settings)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with _state_lock:
        held = getattr(_lock_fds, "by_path", None)
        if held is None:
            held = _lock_fds.by_path = {}
        key = str(state_path)
        if key in held:
            yield
            return
        fd = os.open(str(state_path.parent / "workers.json.lock"), os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            held[key] = fd
            try:
                yield
            finally:
                del held[key]
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)


def load_workers_state(settings: Any) -> dict[str, Any]:
    state_path = get_state_path(settings)
    default_order = [item["id"] for item in CATALOG]
    default_enabled = [item["id"] for item in CATALOG]
    state: dict[str, Any] = {
        "order": list(default_order),
        "enabled": list(default_enabled),
        "cooling": {},
        "models": {},
        "thresholds": {},
        "switch_log": [],
        "last_picked": None,
        "last_check": {},
    }
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw_order = data.get("order")
                if isinstance(raw_order, list):
                    # Keep valid known order items, append any missing catalog items
                    seen = set()
                    cleaned_order = []
                    for wid in raw_order:
                        if wid in _CATALOG_BY_ID and wid not in seen:
                            cleaned_order.append(wid)
                            seen.add(wid)
                    for wid in default_order:
                        if wid not in seen:
                            cleaned_order.append(wid)
                            seen.add(wid)
                    state["order"] = cleaned_order

                raw_enabled = data.get("enabled")
                if isinstance(raw_enabled, list):
                    state["enabled"] = [wid for wid in raw_enabled if wid in _CATALOG_BY_ID]

                raw_cooling = data.get("cooling")
                if isinstance(raw_cooling, dict):
                    now = time.time()
                    cleaned_cooling = {}
                    for wid, cool_info in raw_cooling.items():
                        if isinstance(cool_info, dict):
                            reset_at = cool_info.get("reset_at")
                            if reset_at is None or now < reset_at:
                                cleaned_cooling[wid] = cool_info
                    state["cooling"] = cleaned_cooling

                raw_models = data.get("models")
                if isinstance(raw_models, dict):
                    state["models"] = {
                        str(k): (str(v) if v is not None else None)
                        for k, v in raw_models.items()
                        if k in _CATALOG_BY_ID
                    }

                raw_thresholds = data.get("thresholds")
                if isinstance(raw_thresholds, dict):
                    state["thresholds"] = {
                        str(k): int(v)
                        for k, v in raw_thresholds.items()
                        if k in _CATALOG_BY_ID
                        and isinstance(v, int)
                        and not isinstance(v, bool)
                        and 1 <= v <= 100
                    }

                raw_log = data.get("switch_log")
                if isinstance(raw_log, list):
                    state["switch_log"] = [e for e in raw_log if isinstance(e, dict)][-SWITCH_LOG_LIMIT:]

                last = data.get("last_picked")
                if isinstance(last, str) and last in _CATALOG_BY_ID:
                    state["last_picked"] = last

                raw_checks = data.get("last_check")
                if isinstance(raw_checks, dict):
                    state["last_check"] = {
                        str(k): v
                        for k, v in raw_checks.items()
                        if k in _CATALOG_BY_ID and isinstance(v, dict)
                    }
        except Exception as exc:
            logger.warning("Failed loading workers state from %s: %s", state_path, exc)

    return state


def save_workers_state(settings: Any, state: dict[str, Any]) -> None:
    state_path = get_state_path(settings)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.parent / f"workers.json.tmp.{os.getpid()}.{time.time()}"
    try:
        tmp_path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, state_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
