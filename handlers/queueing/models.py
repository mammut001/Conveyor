"""Queue data models and state enum."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING

from conveyor.core.redaction import redact_text, truncate

if TYPE_CHECKING:
    from channel.types import InboundMessage
    from channel.types import OutboundPort
    from runner import CodexRunner

DEFAULT_MAX_QUEUE_LENGTH = 10


class QueueJobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


@dataclass
class QueuedJob:
    """A job waiting in the queue."""
    id: str
    mode: str
    prompt: str
    channel: str
    chat_id: str
    operator_id: str
    original_text: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    state: QueueJobState = QueueJobState.QUEUED
    position: int = 0
    session_id: str = ""
    refinement_intent: bool = False
    conversation_id: str = ""
    conversation_context: dict = field(default_factory=dict, repr=False)

    _msg: "InboundMessage | None" = field(default=None, repr=False)
    _port: "OutboundPort | None" = field(default=None, repr=False)
    _runner: "CodexRunner | None" = field(default=None, repr=False)

    @property
    def prompt_preview(self) -> str:
        return truncate(redact_text(self.prompt), 200)

    @property
    def original_text_preview(self) -> str:
        return truncate(redact_text(self.original_text), 100)
