from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any, Callable

from conveyor.core.redaction import redact_text, truncate

from ..runtime import roles as runtime_roles

log = logging.getLogger("conveyor.supervisor_service")

WEB_CHANNEL = "web"
WEB_OPERATOR_ID = "web-console"
SUPERVISOR_CHAT_PREFIX = "supwt-"
SUPERVISOR_DURABLE_PREFIX = f"{WEB_CHANNEL}:{WEB_OPERATOR_ID}:{SUPERVISOR_CHAT_PREFIX}"

MAX_PATH_CHARS = 1024
MAX_NAME_CHARS = 120
MAX_PROJECT_NAME_CHARS = 64
MAX_BRANCH_CHARS = 100
MAX_REF_CHARS = 100
MAX_GOAL_CHARS = 8000
MAX_CRITERIA_CHARS = 8000
MAX_REQUEST_ID_CHARS = 128
MAX_REASON_CHARS = 500
MAX_MODEL_CHARS = 120
MAX_EXEC_OUTPUT_PREVIEW_CHARS = 4000

_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_PROJECT_NAME_RE = re.compile(r"^(?![-.])(?!.*\.\.)[\w][\w ._-]{0,63}$")
_PROJECT_CREATE_MARKER = ".conveyor-project-create"
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,119}$")
_FORBIDDEN_REF_SUBSTRINGS = ("..", "@{", "\\", "\x00", "\r", "\n", "\t", " ")
_UI_EXPOSED_EXECUTORS: tuple[tuple[str, str], ...] = (
    # Pool first: it is the recommended choice whenever a pool worker is usable.
    ("pool", "执行者池（自动轮换）"),
    ("pi", "Pi（内置）"),
    ("claude", "Claude Code"),
    ("command-code", "Command Code"),
    ("codex", "Codex CLI"),
    ("antigravity", "Antigravity"),
)
_OVERRIDABLE_ROLES = frozenset({"analyst", "implementer", "reviewer"})
_INFLIGHT_STATES = frozenset({
    "queued",
    "dispatching",
    "analyzing",
    "implementing",
    "reviewing",
    "repair_pending",
})
_ACTIVE_WORKTREE_STATES = _INFLIGHT_STATES | frozenset({"waiting_user"})

# A worktree whose folder was deleted on disk still owns its branch and every commit
# on it; this is the one sentence every route answers with until it is restored.
WORKTREE_FOLDER_MISSING_MESSAGE = "工作目录的文件夹丢了，请先在 项目 里点「恢复工作目录」"


class SupervisorServiceError(Exception):
    """Structured HTTP-mappable error with redacted message and optional code."""

    def __init__(
        self,
        status: int | HTTPStatus,
        message: str,
        *,
        code: str | None = None,
    ) -> None:
        clean = redact_text(str(message or "服务端出错")).strip() or "服务端出错"
        super().__init__(clean)
        self.status = int(status)
        self.message = truncate(clean, 600)
        self.code = code

    @property
    def status_code(self) -> int:
        return self.status

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.message}
        if self.code:
            payload["code"] = self.code
        return payload


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_enabled(settings: Any) -> bool:
    return bool(settings is not None and runtime_roles.enabled(settings))


def require_enabled(settings: Any) -> None:
    if not is_enabled(settings):
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "项目功能还没有打开（需要在服务端设置 CONVEYOR_AGENT_SUPERVISOR_ENABLED=true）",
            code="agent_supervisor_disabled",
        )
