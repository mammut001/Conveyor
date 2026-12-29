"""Follows a running pi process for its job.

Every event that pi writes can become a line in the chat, a stored event of the job (the console
shows them), a record in the log file, and in the end the answer or the error of the job.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, BinaryIO, Callable

from conveyor.core.agent_events import emit_event
from conveyor.core.redaction import redact_text, truncate
from runner import stream_signals
from runner.pi_events import PiEvent, PiOutcome, log_record, parse_pi_event
from runner.pi_tool_limits import LIMITED_TOOLS, tool_time_limit
from runner.types import Job, ProgressCallback, RedactedProseBuffer, StreamedProse

MAX_PI_LOG_BYTES = 2_000_000
MAX_PI_PROGRESS_CHARS = 3_000
# While pi writes, the chat gets the new words at most this often.
PROSE_INTERVAL_SECONDS = 0.12


class _JobLog:
    """One JSON record per line, until the file has taken MAX_PI_LOG_BYTES."""

    file: BinaryIO

    def __init__(self) -> None:
        self._left = MAX_PI_LOG_BYTES

    def write(self, record: dict[str, Any] | None) -> None:
        if not record:
            return
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(line) > self._left:
            self._left = 0
            return
        self.file.write(line)
        self.file.flush()
        self._left -= len(line)


class PiStream:
    def __init__(self, settings: Any, job: Job, on_progress: ProgressCallback) -> None:
        self.outcome = PiOutcome()
        self._settings = settings
        self._job = job
        self._on_progress = on_progress
        self._log = _JobLog()
        self._quiet = (getattr(settings, "conveyor_progress_mode", "") or "").lower() == "quiet"
        self._thinking = stream_signals.ThinkingIndicator()
        self._pulse = stream_signals.ToolPulse()
        # Shell and search calls by id: start, time limit, line. Calls can run side by side.
        self._running: dict[str, tuple[float, float, str]] = {}
        # The answer while it is being written: what the chat shows, and what is not stored yet.
        self._prose = RedactedProseBuffer()
        self._shown = ""
        self._shown_at = float("-inf")
        self._unstored: list[str] = []

    async def read(self, process: asyncio.subprocess.Process, stop: Callable[..., Awaitable[Any]]) -> None:
        """Read until pi closes its output. ``stop`` ends pi when one command runs too long."""
        assert process.stdout is not None and self._job.log_path is not None
        with self._job.log_path.open("ab") as self._log.file:
            line: asyncio.Future[bytes] | None = None
            try:
                # The limit is checked on every pass: a command that keeps printing is stopped too.
                while not self._over_time():
                    line = line or asyncio.ensure_future(process.stdout.readline())
                    # Pi says nothing while a command is silent, so the pulse needs a timer.
                    tick = max(0.05, min(1.0, stream_signals.TOOL_PULSE_INTERVAL_SECONDS / 2.0))
                    if not (await asyncio.wait({line}, timeout=tick))[0]:
                        await self._send_pulse()
                        continue
                    try:
                        raw = line.result()
                    except (ValueError, asyncio.LimitOverrunError):
                        self._job.error = "Pi output event exceeded the safe size limit."
                        if process.returncode is None:
                            process.terminate()
                        return
                    line = None
                    if not raw:
                        return
                    event = _decode(raw)
                    if event is not None:
                        await self._take(event)
                await stop(process)
            finally:
                if line is not None:
                    line.cancel()
                # The last words must survive the end of the output, a time-out and a cancel.
                self._finish_prose()

    async def _take(self, event: dict[str, Any]) -> None:
        parsed = parse_pi_event(event)
        now = time.monotonic()
        self._time_tools(parsed, event.get("args"), now)
        if parsed.thinking:
            await self._note_thinking(now)
        elif parsed.kind or parsed.result:
            # Pi mixes empty events into its reasoning; those do not interrupt it.
            self._thinking.interrupted()
        if event.get("type") == "agent_end" and self.outcome.ends and not self.outcome.error:
            self.outcome.error = "Pi 返回了多个结束事件，无法确认最终结果。"
        self.outcome.add(event, parsed)
        if self.outcome.usage:
            self._job.usage = self.outcome.usage
        if parsed.kind == "assistant.delta":
            await self._add_prose(parsed.delta)
        elif parsed.kind:
            await self._show_and_store(parsed)

    def _time_tools(self, parsed: PiEvent, args: Any, now: float) -> None:
        if parsed.kind == "tool.started":
            self._pulse.started(parsed.progress, now, parsed.tool_call_id)
            name = (parsed.payload or {}).get("name")
            if name in LIMITED_TOOLS:
                limit = tool_time_limit(self._job, name, args)
                self._running[parsed.tool_call_id or ""] = (now, limit, parsed.progress)
        elif parsed.kind in ("tool.completed", "tool.failed"):
            self._pulse.ended(parsed.tool_call_id)
            self._running.pop(parsed.tool_call_id or "", None)
        elif parsed.kind or parsed.result:
            self._pulse.ended()  # the agent has moved on

    def _over_time(self) -> bool:
        now = time.monotonic()
        for started, limit, line in self._running.values():
            if now - started >= limit:
                self._job.tool_limit_hit = True
                self._job.error = self._job.last_event = (
                    f"单条命令运行超过 {limit:g} 秒，任务已停止：{line}。"
                    "此前已做的修改会保留，请缩小范围后重试。"
                )
                return True
        return False

    async def _send_pulse(self) -> None:
        if not self._quiet and (line := self._pulse.take(time.monotonic())):
            await self._progress(line)

    async def _note_thinking(self, now: float) -> None:
        self._thinking.reasoning(now)
        if line := self._thinking.take(now):
            self._finish_prose()
            await self._progress(line)

    async def _add_prose(self, piece: str) -> None:
        if ready := self._prose.feed(piece):
            self._unstored.append(ready)
            self._shown = (self._shown + ready)[-MAX_PI_PROGRESS_CHARS:]
            self._job.last_event = self._shown[-1200:]
        now = time.monotonic()
        if now - self._shown_at >= PROSE_INTERVAL_SECONDS:
            self._shown_at = now
            self._store_prose()
            if self._shown:
                await self._on_progress(StreamedProse(f"{self._shown} ▍"))

    async def _show_and_store(self, parsed: PiEvent) -> None:
        last_word = self._finish_prose()  # what was written before this event is stored before it
        if parsed.kind == "tool.started":
            self._shown = ""
            await self._progress(truncate(redact_text(parsed.progress), 1200))
        elif parsed.kind == "assistant.completed" and last_word:
            self._shown = (self._shown + last_word)[-MAX_PI_PROGRESS_CHARS:]
            self._job.last_event = self._shown[-1200:]
            await self._on_progress(StreamedProse(f"{self._shown} ▍"))
        self._emit(parsed.kind, parsed.payload or {}, tool_call_id=parsed.tool_call_id)
        self._log.write(log_record(parsed))

    async def _progress(self, line: str) -> None:
        self._job.last_event = line
        await self._on_progress(line)

    def _store_prose(self) -> None:
        """One stored event and one log record for all words since the last time."""
        text = "".join(self._unstored)
        self._unstored.clear()
        if text:
            self._log.write({"kind": "assistant.delta", "payload": {"text": text}})
            self._emit("assistant.delta", {"text": text})

    def _finish_prose(self) -> str:
        """Store everything, and return the last word: it was held back in case it was half a secret."""
        last_word = self._prose.flush()
        self._unstored.append(last_word)
        self._store_prose()
        return last_word

    def _emit(self, kind: str, payload: dict[str, Any], **ids: Any) -> None:
        if self._job.external_id:
            try:
                emit_event(self._settings, kind, str(self._job.external_id), payload, **ids)
            except Exception:
                pass  # the stored events are a copy: losing one must not end the job


def _decode(raw: bytes) -> dict[str, Any] | None:
    try:
        event = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None
