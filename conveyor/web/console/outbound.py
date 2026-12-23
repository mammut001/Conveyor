"""Outbound port for Web Console requests."""
from __future__ import annotations

import logging
import uuid
from typing import Any

from channel.types import InboundMessage

logger = logging.getLogger("conveyor.web")


class WebOutbound:
    """Outbound port for Web Console requests.

    Routes replies to TranscriptStore (for browser chat UI persistence)
    and emits real-time events via emit_event.
    """

    supports_inline_buttons = False
    supports_attachments = False
    wait_for_job = False

    def __init__(
        self,
        settings: Any = None,
        durable_session_id: str = "",
        *,
        is_codex: bool = False,
        prompt: str = "",
    ) -> None:
        self.settings = settings
        self.durable_session_id = durable_session_id
        self.is_codex = is_codex
        self.prompt = prompt
        self.last_job: Any = None
        self.turn_id = uuid.uuid4().hex
        self._delivered_final = False
        self._user_persisted = False
        self.handles_transcript_directly = True

    def on_job_submitted(self, job: Any) -> None:
        self.last_job = job

    def persist_request(self, msg: InboundMessage, text: str | None = None) -> None:
        """Store the session row and the owner's message before any model call.

        A failed model call must not lose the owner's question: once the request
        is accepted the session exists, so the transcript keeps the question and
        the failure reason after a reload instead of 404-ing.
        """
        if self._user_persisted or not self.settings or not self.durable_session_id:
            return
        user_text = (text if text is not None else (self.prompt or msg.text)) or ""
        if not user_text.strip():
            return
        try:
            from conveyor.core.transcript_store import get_transcript_store
            get_transcript_store(self.settings).append(
                self.durable_session_id, "user", user_text, kind="chat",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
            self._user_persisted = True
        except Exception:
            logger.exception("Failed to persist web task request to TranscriptStore")

    def note_provider_failure(self, msg: InboundMessage, text: str) -> None:
        """Keep the question plus a plain-Chinese reason when the model call failed.

        The 提问 request is accepted (202) before the model answers, so the
        session detail must show what failed; otherwise the owner reloads into a
        session that does not exist and the question is gone.
        """
        if not self.settings or not self.durable_session_id:
            return
        self.persist_request(msg)
        if self._delivered_final or not text:
            return
        self._delivered_final = True
        try:
            from conveyor.core.transcript_store import get_transcript_store
            get_transcript_store(self.settings).append(
                self.durable_session_id, "assistant", text, kind="error",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
        except Exception:
            logger.exception("Failed to persist web task failure to TranscriptStore")

    def record_task_turn(self, msg: InboundMessage, job_id: str, user_text: str, assistant_text: str) -> None:
        """Keep a finished task run's request and final answer in the session transcript."""
        if not self.settings or not self.durable_session_id:
            return
        from conveyor.core.transcript_store import get_transcript_store
        store = get_transcript_store(self.settings)
        if self._user_persisted:
            # The request was stored when it was accepted; only the answer is new.
            store.append(
                self.durable_session_id, "assistant", assistant_text or "",
                job_id=job_id, kind="codex", channel=msg.channel,
                operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
            return
        store.append_turn(
            self.durable_session_id, user_text or "", assistant_text or "",
            job_id=job_id, kind="codex", channel=msg.channel,
            operator_id=msg.operator_id, source_chat_id=msg.chat_id,
        )

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        if text in ("💭 …", "⏳ 收到，处理中...", "⏳ 收到, 处理中..."):
            return "web-placeholder"
        if self.is_codex:
            return "web-reply"
        self._persist_turn(msg, text, kind="chat")
        return "web-reply"

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        if self.is_codex:
            return "web-event"
        self._persist_turn(msg, text, kind="chat")
        return "web-event"

    async def edit_progress(self, msg: InboundMessage, _placeholder_id: str, text: str) -> bool:
        if self.is_codex:
            return True
        # Streaming chunk: ends with " ▍" or is intermediate search status
        if text.endswith(" ▍") or text.startswith("🔎 搜索：") or text.startswith("↪️"):
            clean = text[:-2].strip() if text.endswith(" ▍") else text
            if self.settings:
                try:
                    from conveyor.agents.agent_events import emit_event
                    emit_event(
                        self.settings,
                        "assistant.delta",
                        self.turn_id,
                        {"text": clean},
                        session_id=msg.chat_id,
                    )
                except Exception:
                    logger.debug("Could not emit assistant.delta", exc_info=True)
            return True
        # Final answer delivered via edit_progress
        self._persist_turn(msg, text, kind="chat")
        return True

    async def deliver_final(self, msg: InboundMessage, _placeholder_id: str, text: str) -> bool:
        if not self.is_codex:
            self._persist_turn(msg, text, kind="chat")
        return True

    async def reply_with_buttons(self, msg: InboundMessage, text: str, _buttons: list[list[dict]]) -> str | None:
        return await self.reply(msg, text)

    async def send_image(self, _chat_id: str, _image_path: str, *, caption: str | None = None) -> None:
        return None

    def _persist_turn(self, msg: InboundMessage, text: str, *, kind: str = "chat") -> None:
        if self._delivered_final or not self.settings or not self.durable_session_id:
            return
        self._delivered_final = True
        user_text = self.prompt or msg.text
        try:
            from conveyor.core.transcript_store import get_transcript_store
            store = get_transcript_store(self.settings)
            if self._user_persisted:
                store.append(
                    self.durable_session_id, "assistant", text, kind=kind,
                    channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
                )
            else:
                store.append_turn(
                    self.durable_session_id,
                    user_text,
                    text,
                    channel=msg.channel,
                    operator_id=msg.operator_id,
                    source_chat_id=msg.chat_id,
                    kind=kind,
                )
        except Exception:
            logger.exception("Failed to persist web turn to TranscriptStore")
        try:
            from conveyor.agents.agent_events import emit_event
            emit_event(
                self.settings,
                "assistant.completed",
                self.turn_id,
                {"text": text},
                session_id=msg.chat_id,
            )
        except Exception:
            logger.debug("Failed to emit assistant.completed", exc_info=True)
