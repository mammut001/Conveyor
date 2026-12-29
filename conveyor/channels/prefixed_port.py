"""An outbound port that puts a line in front of every message."""
from __future__ import annotations

from channel.types import InboundMessage, OutboundPort


class PrefixedOutboundPort(OutboundPort):
    supports_inline_buttons = False
    supports_attachments = False

    def __init__(self, inner: OutboundPort, prefix: str) -> None:
        self._inner = inner
        self._prefix = prefix
        self.supports_inline_buttons = getattr(inner, "supports_inline_buttons", False)
        self.supports_attachments = getattr(inner, "supports_attachments", False)
        self.handles_transcript_directly = getattr(inner, "handles_transcript_directly", False)

    def _prefix_text(self, text: str) -> str:
        return f"{self._prefix}\n\n{text}" if text else self._prefix

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        # Leave placeholder replies unprefixed so ports like WebChatPort still
        # recognise them as placeholders instead of final answers.
        out = text if text in ("⏳ 收到，处理中...", "⏳ 收到, 处理中...", "💭 …") else self._prefix_text(text)
        return await self._inner.reply(msg, out)

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        return await self._inner.send_new(msg, self._prefix_text(text))

    async def edit_progress(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        return await self._inner.edit_progress(msg, placeholder_id, self._prefix_text(text))

    async def deliver_final(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        return await self._inner.deliver_final(msg, placeholder_id, self._prefix_text(text))

    async def send_failure(self, msg: InboundMessage, text: str) -> str | None:
        return await self._inner.send_failure(msg, self._prefix_text(text))

    async def note_queued(self, msg: InboundMessage, text: str) -> None:
        return await self._inner.note_queued(msg, self._prefix_text(text))

    async def reply_with_buttons(self, msg: InboundMessage, text: str, buttons: list[list[dict]]) -> str | None:
        return await self._inner.reply_with_buttons(msg, self._prefix_text(text), buttons)
