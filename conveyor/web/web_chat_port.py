"""web_chat_port.py — SSE port for the web console chat bridge."""
from __future__ import annotations

import logging
import queue
import time
from typing import Any

from channel.types import InboundMessage, OutboundPort
from conveyor.core.tool_confirm import get_pending, _CONFIRM_TTL_SECONDS
from conveyor.core.transcript_store import get_transcript_store

logger = logging.getLogger("conveyor.web_chat")

# Failed runs come back in a few fixed shapes: `出错了：…` (runner/operators/run.py),
# `[error] …` (handlers/jobs.py) and `<中文说明>\n原始信息：<raw>` (runner/pi_agent.py and the
# refinement guard). Those are stored and streamed as failures, not as ordinary answers.
_FAILURE_PREFIXES = ("出错了：", "[error]")
_FAILURE_MARKER = "\n原始信息："


def is_failure_text(text: str) -> bool:
    value = (text or "").strip()
    return value.startswith(_FAILURE_PREFIXES) or _FAILURE_MARKER in value


class WebChatPort(OutboundPort):
    supports_inline_buttons = True
    supports_attachments = False
    handles_transcript_directly = True

    def __init__(
        self,
        event_queue: queue.Queue,
        settings: Any,
        durable_session_id: str,
        *,
        prompt: str = "",
    ) -> None:
        self.queue = event_queue
        self.settings = settings
        self.durable_session_id = durable_session_id
        self.prompt = prompt
        self._delivered_final = False
        self._final_text = ""
        self._final_kind = ""
        self._user_persisted = False
        self.placeholder_id = "web-chat-placeholder"
        self._approval_emitted = False
        # Set when this turn handed the request to an agent job; the job can
        # outlive the HTTP stream, and its answer is still saved to history.
        self.job_id = ""

    def persist_request(self, msg: InboundMessage) -> None:
        """Store the session row and the owner's question before the model call.

        A failed model call (or a dropped stream) must not lose the question:
        the session exists from the moment the request is accepted.
        """
        if self._user_persisted or not self.settings or not self.durable_session_id:
            return
        user_text = self.prompt or msg.text
        if not user_text or not user_text.strip():
            return
        try:
            get_transcript_store(self.settings).append(
                self.durable_session_id, "user", user_text, kind="chat",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
            self._user_persisted = True
        except Exception:
            logger.exception("Failed to persist web chat request to TranscriptStore")

    def note_provider_failure(self, msg: InboundMessage, text: str) -> None:
        """Keep the question and the plain reason a model call failed.

        The SSE stream still emits the bubble (with the raw detail under 详情);
        storing it here means the session shows the failure after a reload.
        """
        self.persist_request(msg)
        if self._delivered_final or not self.settings or not self.durable_session_id or not text:
            return
        self._delivered_final = True
        self._final_text = text
        self._final_kind = "error"
        try:
            get_transcript_store(self.settings).append(
                self.durable_session_id, "assistant", text, kind="error",
                channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id,
            )
        except Exception:
            logger.exception("Failed to persist web chat failure to TranscriptStore")

    def on_job_submitted(self, queued_job: Any) -> None:
        self.job_id = str(getattr(queued_job, "id", "") or "")
        if self.job_id:
            self.emit("job", {"job_id": self.job_id})
        # Record the request as soon as a job exists: if the phone loses the
        # stream, history shows the server has it, so the client does not
        # resend it and start a second job.
        if self._user_persisted or not self.settings or not self.durable_session_id:
            return
        try:
            get_transcript_store(self.settings).append(
                self.durable_session_id, "user", self.prompt or str(getattr(queued_job, "prompt", "")),
                kind="chat", channel=str(getattr(queued_job, "channel", "") or "web"),
                operator_id=str(getattr(queued_job, "operator_id", "") or ""),
                source_chat_id=str(getattr(queued_job, "chat_id", "") or ""),
            )
            self._user_persisted = True
        except Exception:
            logger.exception("Failed to persist web chat request to TranscriptStore")

    async def note_queued(self, msg: InboundMessage, text: str) -> None:
        """Show the queue notice without making it this turn's final answer.

        The job runs later through this same port; its answer must still be
        saved, which a final-marked notice used to prevent.
        """
        self.emit("message", {"text": text})
        self._persist_turn(msg, text, kind="status", final=False)

    def emit(self, event: str, data: dict[str, Any]) -> None:
        self.queue.put((event, data))

    def emit_subagent(self, data: dict[str, Any]) -> None:
        self.emit("subagent", data)

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        if text.startswith("⏳"):
            self.emit("status", {"text": text})
            return self.placeholder_id
        if text.startswith("💭"):
            return self.placeholder_id
        self._deliver(msg, text)
        return self.placeholder_id

    def _deliver(self, msg: InboundMessage, text: str) -> None:
        """Emit and store a final message, marking a failed run as one."""
        if is_failure_text(text):
            self.emit("message", {"text": text, "failure": {"detail": ""}})
            self._persist_turn(msg, text, kind="error")
            return
        self.emit("message", {"text": text})
        self._persist_turn(msg, text, kind="chat")

    async def send_failure(self, msg: InboundMessage, text: str) -> str | None:
        """A run ended with an error: always a failure card, whatever the text looks like."""
        self.emit("message", {"text": text, "failure": {"detail": ""}})
        self._persist_turn(msg, text, kind="error")
        return "web-chat-msg"

    async def send_notice(self, msg: InboundMessage, text: str) -> str | None:
        """A calm status line (e.g. a cancelled run), never a failure card."""
        self.emit("message", {"text": text, "kind": "notice"})
        self._persist_turn(msg, text, kind="notice")
        return "web-chat-msg"

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        if self._is_redundant_note(text):
            return "web-chat-msg"
        if text.startswith("💭") or text.startswith("⏳"):
            return self.placeholder_id
        self._deliver(msg, text)
        return "web-chat-msg"

    def _is_redundant_note(self, text: str) -> bool:
        # ask_chat's default placeholder note after a confirmation request;
        # the approval card already says it.
        return self._approval_emitted and text.strip() == "已请求确认"

    async def edit_progress(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        if self._is_redundant_note(text):
            return True
        if text.endswith(" ▍"):
            clean = text[:-2]
            self.emit("delta", {"text": clean})
            return True
        # Every other progress line, prose included, is status only: the answer
        # comes through deliver_final, so an earlier line never ends the turn.
        self.emit("status", {"text": text})
        return True

    async def deliver_final(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        """The turn's answer, shown and saved.

        Only a repeat of the answer already stored is skipped; an interim
        message (a queue or retry notice, an approval card) is not the answer.
        """
        if self._delivered_final and text == self._final_text:
            return True
        if self._is_redundant_note(text):
            return True
        self._deliver(msg, text)
        return True

    async def reply_with_buttons(
        self, msg: InboundMessage, text: str, buttons: list[list[dict]]
    ) -> str | None:
        token = None
        for row in buttons:
            for btn in row:
                cb = btn.get("callback_data", "")
                if cb.startswith("tool:confirm:"):
                    token = cb[len("tool:confirm:"):]
                    break
            if token:
                break

        if token:
            pending = get_pending(token)
            tool_name = pending.tool_name if pending else ""
            arg = pending.arg if pending else ""
            summary = ""
            for line in text.splitlines():
                if line.startswith("说明:"):
                    summary = line[len("说明:"):].strip()
                    break
            if not summary and pending:
                if pending.tool_name == "reminders.cancel":
                    from personal_tools.reminders import cancel_summary
                    summary = cancel_summary(self.settings, pending.operator_id, pending.arg) or ""
                if not summary:
                    from conveyor.core.tool_registry import get_tool
                    spec = get_tool(pending.tool_name)
                    summary = spec.summary if spec else pending.tool_name

            expires_in = int(_CONFIRM_TTL_SECONDS)
            if pending:
                expires_in = max(0, int(pending.expires_at - time.time()))

            self._approval_emitted = True
            self.emit("approval", {
                "id": token,
                "tool_name": tool_name,
                "arg": arg,
                "summary": summary,
                "text": text,
                "expires_in_seconds": expires_in,
            })
            metadata: dict[str, Any] = {"approval_id": token, "tool_name": tool_name, "arg": arg}
            if tool_name == "reminders.cancel" and summary.startswith("取消提醒 #"):
                metadata["summary"] = summary
            self._persist_turn(
                msg, text, kind="tool_approval",
                metadata=metadata,
            )
            return "web-chat-approval"

        self.emit("message", {"text": text})
        self._persist_turn(msg, text, kind="chat")
        return "web-chat-msg"

    async def fetch_attachment(self, msg: InboundMessage, attachment: Any) -> bytes | None:
        return None

    def _persist_turn(
        self,
        msg: InboundMessage,
        text: str,
        *,
        kind: str = "chat",
        metadata: dict[str, Any] | None = None,
        final: bool = True,
    ) -> None:
        if final:
            if self._delivered_final and text == self._final_text:
                return
            self._delivered_final = True
            self._final_text = text
            self._final_kind = kind
        elif self._delivered_final:
            return
        if not self.settings or not self.durable_session_id:
            return
        user_text = self.prompt or msg.text
        ident = dict(channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id)
        try:
            store = get_transcript_store(self.settings)
            if self._user_persisted:
                # The request was stored when it was accepted; only the reply is new.
                store.append(
                    self.durable_session_id, "assistant", text, kind=kind, metadata=metadata, **ident,
                )
            else:
                store.append(self.durable_session_id, "user", user_text, kind="chat", **ident)
                self._user_persisted = True
                store.append(
                    self.durable_session_id, "assistant", text, kind=kind, metadata=metadata, **ident,
                )
        except Exception:
            logger.exception("Failed to persist web chat turn to TranscriptStore")


class CollectingPort:
    supports_inline_buttons = False
    supports_attachments = False

    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, msg: InboundMessage, text: str) -> str | None:
        self.replies.append(text)
        return "ok"

    async def send_new(self, msg: InboundMessage, text: str) -> str | None:
        self.replies.append(text)
        return "ok"

    async def edit_progress(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        self.replies.append(text)
        return True

    @property
    def result_text(self) -> str:
        return "\n".join(self.replies).strip()
