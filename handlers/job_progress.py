"""handlers/job_progress.py — progress callback state machine for Codex jobs."""
from __future__ import annotations

import logging

from channel.types import InboundMessage, OutboundPort
from conveyor.core.redaction import truncate
from runner.types import StreamedProse

logger = logging.getLogger(__name__)

PLACEHOLDER_TEXT = "⏳ 收到，处理中..."

# Compact-mode fallback status when the channel cannot edit_progress
# (e.g. Feishu, or after a Telegram latch fires). One status line
# per job keeps the chat clean instead of dropping a fresh bubble
# on every progress callback.
COMPACT_FALLBACK_TEXT = "仍在处理..."

_TOOL_INDICATOR_PREFIX = ("🔧", "\U0001f527")
_THOUGHT_INDICATOR_PREFIX = ("💭", "\U0001f4ad")
_TOOL_PULSE_PREFIX = ("🔧", "\U0001f527")


def _is_prose_progress_text(text: str) -> bool:
    """True when ``text`` is a chunk of agent prose (top-level
    message / summary / text / delta or ``agent_message`` text) rather
    than a tool indicator, thinking indicator, or tool pulse.

    Mirrors the prefix check in ``runner/streaming.py``; kept here so
    handlers can defend the final-answer path even if a direct
    ``port.edit_progress`` call bypasses the streaming filter.
    """
    if not text:
        return False
    if text.startswith(_TOOL_INDICATOR_PREFIX) or text.startswith(_TOOL_PULSE_PREFIX):
        return False
    if text.startswith(_THOUGHT_INDICATOR_PREFIX):
        return False
    return True


def _normalize_mode(mode: str | None) -> str:
    if mode in ("verbose", "compact", "quiet"):
        return mode
    return "compact"


class JobProgress:
    """Async progress callback that tracks input dedupe separately from shown text."""

    def __init__(
        self,
        msg: InboundMessage,
        port: OutboundPort,
        settings,
        mode: str,
        queue_job_id: str | None,
        placeholder_id,
    ) -> None:
        self.msg = msg
        self.port = port
        self.settings = settings
        self.mode = mode
        self.queue_job_id = queue_job_id
        self.placeholder_id = placeholder_id
        self.last_seen: str = PLACEHOLDER_TEXT
        self.shown: str = PLACEHOLDER_TEXT
        self.edit_broken: bool = False

    async def __call__(self, message_text: str) -> None:
        # A runner that streams text also stores its assistant.delta event;
        # truncate() below would drop the StreamedProse marker.
        already_stored = isinstance(message_text, StreamedProse)
        outgoing = truncate(message_text)
        if self.queue_job_id and not already_stored:
            try:
                from conveyor.agents.agent_events import emit_event
                emit_event(
                    self.settings, "assistant.delta", self.queue_job_id,
                    {"text": outgoing}, session_id=self.msg.chat_id,
                )
            except Exception:
                logger.exception("Could not persist assistant progress")
        if outgoing == self.last_seen:
            return
        if self.mode == "quiet":
            # Only last_seen moves: shown stays at what the port accepted so
            # final delivery still sends the answer when quiet suppresses it.
            self.last_seen = outgoing
            return
        if (
            self.mode == "compact"
            and _is_prose_progress_text(outgoing)
            and not (self.msg.channel == "web" and outgoing.endswith(" ▍"))
        ):
            self.last_seen = outgoing
            return
        if self.placeholder_id is not None and not self.edit_broken:
            if outgoing == self.shown:
                self.last_seen = outgoing
                return
            ok = await self.port.edit_progress(self.msg, self.placeholder_id, outgoing)
            if ok:
                self.last_seen = outgoing
                self.shown = outgoing
                return
            self.edit_broken = True
            if self.mode == "compact":
                # Latch + compact: substitute a single status line instead of
                # forwarding the original text on every progress event.
                await self.port.send_new(self.msg, COMPACT_FALLBACK_TEXT)
                self.last_seen = COMPACT_FALLBACK_TEXT
                self.shown = COMPACT_FALLBACK_TEXT
                return
            if self.mode == "quiet":
                self.last_seen = outgoing
                return
        # Already latched in compact/quiet: drop further intermediates.
        # Only verbose keeps flooding send_new (legacy debug mode).
        if self.edit_broken and self.mode in ("compact", "quiet"):
            self.last_seen = outgoing
            return
        await self.port.send_new(self.msg, outgoing)
        self.last_seen = outgoing
        self.shown = outgoing
