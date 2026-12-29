"""What pi says on its output (``pi --mode json``): one JSON event per line.

The job runner, the supervisor and the check of a worker read the same stream and must agree on
what counts as an answer and what as an error.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from conveyor.core.redaction import redact_text, truncate, whole_characters

# Room for one event. The last one (agent_end) repeats every message of the run, with the results
# of all tools.
MAX_PI_STREAM_LINE = 32_000_000


@dataclass(frozen=True)
class PiEvent:
    progress: str = ""
    result: str = ""
    error: str = ""
    kind: str = ""
    payload: dict[str, Any] | None = None
    tool_call_id: str | None = None
    # The model is reasoning. The text of it is never kept, shown or logged.
    thinking: bool = False
    # Streamed text as it came. Never show or log it: a secret can be split over two pieces, so
    # the reader redacts it once the whole word is there (RedactedProseBuffer).
    delta: str = ""


class PiOutcome:
    """How a pi process ended: its answer or its error, and the tokens it used.

    Pi starts again by itself after a temporary error of the provider and after it has shortened
    a conversation that grew too long. Every start is announced (``agent_start``), and only what
    came after the last one counts.
    """

    def __init__(self) -> None:
        self.usage: dict[str, int] = {}
        self._start()

    def _start(self) -> None:
        self.text = ""
        self.error = ""
        self.stop_reason: str | None = None
        self.ends = 0

    def add(self, event: dict[str, Any], parsed: PiEvent) -> None:
        for key, value in (usage_from_event(event) or {}).items():
            self.usage[key] = self.usage.get(key, 0) + value
        if event.get("type") == "agent_start":
            self._start()
        self.error = self.error or parsed.error
        if event.get("type") == "agent_end":
            self.ends += 1
            message = _last_message(event)
            if message is not None:
                self.stop_reason = message.get("stopReason")
            self.text = parsed.result or self.text

    @property
    def complete(self) -> bool:
        """The last run ended once, with an answer and without an error."""
        return self.ends == 1 and bool(self.text.strip()) and not self.error


def decode_pi_event(line: bytes | str) -> dict[str, Any] | None:
    """One line of the output. None: it is no event, for example a warning of Node."""
    try:
        event = json.loads(line if isinstance(line, str) else line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def shortened(event: dict[str, Any]) -> dict[str, Any] | None:
    """An event for a reader that keeps them all: what PiOutcome needs, and a trace of the rest.

    Pi writes every message several times, with the results of the tools. None: nothing to keep.
    """
    kind = event.get("type")
    if kind in _REPEATS:
        return None
    if kind == "agent_end":
        last = _last_message(event)
        return {**event, "messages": [_words_of(last)] if last else []}
    if kind == "message_end" and isinstance(event.get("message"), dict):
        message = event["message"]
        return {**event, "message": _words_of(message)} if message.get("role") == "assistant" else None
    if kind == "tool_execution_end":
        return {key: value for key, value in event.items() if key != "result"}
    return event


def _words_of(message: dict[str, Any]) -> dict[str, Any]:
    """What the model said and how that ended, without its reasoning and what tools got or gave."""
    kept = {key: message[key] for key in ("role", "stopReason", "errorMessage", "usage") if key in message}
    if message.get("role") == "assistant" and isinstance(message.get("content"), list):
        kept["content"] = [
            block for block in message["content"] if isinstance(block, dict) and block.get("type") == "text"
        ]
    return kept


def parse_pi_event(event: dict[str, Any]) -> PiEvent:
    parse = _PARSERS.get(str(event.get("type") or ""))
    return parse(event) if parse else PiEvent()


def log_record(parsed: PiEvent) -> dict[str, Any] | None:
    """What the job log keeps of an event. Streamed text is logged by the reader, once it is safe."""
    if not parsed.kind or parsed.kind == "assistant.delta":
        return None
    record: dict[str, Any] = {"kind": parsed.kind}
    if parsed.payload:
        record["payload"] = parsed.payload
    if parsed.tool_call_id:
        record["tool_call_id"] = parsed.tool_call_id
    return record


def usage_from_event(event: dict[str, Any]) -> dict[str, int] | None:
    """The tokens of one request: pi reports them with every assistant ``message_end``.

    The names are those of Codex, whose ``input_tokens`` include the cached ones
    (scripts/metrics_report.py, scripts/health_snapshot.py).
    """
    if str(event.get("type") or "") != "message_end":
        return None
    message = event.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None

    def count(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    cached = count("cacheRead")
    return {
        "input_tokens": count("input") + cached,
        "cached_input_tokens": cached,
        "output_tokens": count("output"),
    }


def _tool_started(event: dict[str, Any]) -> PiEvent:
    name = str(event.get("toolName") or "tool")[:128]
    args = event.get("args") if isinstance(event.get("args"), dict) else {}
    detail = ""
    if name == "bash" and isinstance(args.get("command"), str):
        detail = " ".join(args["command"].strip().splitlines())[:64]
    elif name in {"read", "write", "edit", "ls"} and isinstance(args.get("path"), str):
        detail = args["path"].strip()[:64]
    elif name in {"grep", "find"} and isinstance(args.get("pattern"), str):
        detail = args["pattern"].strip()[:64]
    # A path or grep pattern can hold newlines; a progress label is one line.
    detail = " ".join(redact_text(whole_characters(detail)).split())
    return PiEvent(
        progress=f"🔧 {name}: {detail}" if detail else f"🔧 {name}...",
        kind="tool.started",
        payload={"name": name, "status": "running"},
        tool_call_id=_call_id(event),
    )


def _tool_ended(event: dict[str, Any]) -> PiEvent:
    status = "failed" if event.get("isError") else "completed"
    return PiEvent(kind=f"tool.{status}", payload={"status": status}, tool_call_id=_call_id(event))


def _message_update(event: dict[str, Any]) -> PiEvent:
    update = event.get("assistantMessageEvent")
    if not isinstance(update, dict):
        return PiEvent()
    kind, delta = str(update.get("type") or ""), update.get("delta")
    if kind == "text_delta" and isinstance(delta, str) and delta:
        text = redact_text(whole_characters(delta))[:1200]
        return PiEvent(progress=text, kind="assistant.delta", payload={"text": text}, delta=delta)
    return PiEvent(thinking=kind in ("thinking_start", "thinking_delta"))


def _message_end(event: dict[str, Any]) -> PiEvent:
    message = event.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return PiEvent()
    if str(message.get("stopReason") or "") == "error" or message.get("errorMessage"):
        return _failed(message.get("errorMessage") or "Pi execution failed")
    text = _assistant_text(message)
    return PiEvent(result=truncate(redact_text(text), 16_000)) if text else PiEvent()


def _agent_end(event: dict[str, Any]) -> PiEvent:
    message = _last_message(event)
    if message is None or message.get("role") != "assistant":
        return _failed("Pi 未返回最终助手消息。")
    stop_reason = str(message.get("stopReason") or "")
    if message.get("errorMessage") or (stop_reason and stop_reason != "stop"):
        return _failed(message.get("errorMessage") or f"Pi 响应未完整结束（{stop_reason}）")
    text = _assistant_text(message)
    if not text:
        return _failed("Pi 最终消息没有文本结果。")
    clean = truncate(redact_text(text), 16_000)
    return PiEvent(result=clean, kind="assistant.completed", payload={"text": clean})


def _retry_waits(event: dict[str, Any]) -> PiEvent:
    delay, attempt, most = (event.get(key) for key in ("delayMs", "attempt", "maxAttempts"))
    when = f"{delay / 1000:g} 秒后" if isinstance(delay, (int, float)) else "稍后"
    count = f"（第 {attempt} 次，最多 {most} 次）" if attempt and most else ""
    return _status(f"模型服务暂时出错，{when}自动重试{count}")


def _compaction_started(event: dict[str, Any]) -> PiEvent:
    return _status("对话太长，正在压缩前面的内容...")


def _status(text: str) -> PiEvent:
    return PiEvent(progress=f"⏳ {text}", kind="system.status", payload={"text": text})


def _error(event: dict[str, Any]) -> PiEvent:
    return _failed(event.get("message") or event.get("error") or "Pi execution failed")


# Events that hold nothing that does not come again in another one.
_REPEATS = frozenset({
    "message_start", "message_update", "tool_execution_update", "turn_start", "turn_end",
})
_PARSERS = {
    "tool_execution_start": _tool_started,
    "tool_execution_end": _tool_ended,
    "message_update": _message_update,
    "message_end": _message_end,
    "agent_end": _agent_end,
    "auto_retry_start": _retry_waits,
    "compaction_start": _compaction_started,
    "error": _error,
}


def _failed(reason: Any) -> PiEvent:
    error = truncate(redact_text(whole_characters(str(reason))), 3_000)
    return PiEvent(error=error, kind="agent.error", payload={"text": error})


def _call_id(event: dict[str, Any]) -> str | None:
    return str(event.get("toolCallId") or "")[:128] or None


def _last_message(event: dict[str, Any]) -> dict[str, Any] | None:
    messages = event.get("messages")
    last = messages[-1] if isinstance(messages, list) and messages else None
    return last if isinstance(last, dict) else None


def _assistant_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    texts = [
        block["text"].strip() for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return whole_characters("\n".join(text for text in texts if text))
