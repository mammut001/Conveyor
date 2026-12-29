"""Merge error codes and the merge error type."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any

from conveyor.agents import supervisor_diff as diff_mod
from conveyor.agents.supervisor.service import common as service_common
from conveyor.core.redaction import redact_text

MAX_MESSAGE_CHARS = 200

# --------------------------------------------------------------------------
# error / blocker codes
# --------------------------------------------------------------------------
CODE_INVALID_BODY = "invalid_body"
CODE_CONFIRM_REQUIRED = "confirm_required"
CODE_INVALID_MESSAGE = "invalid_message"
CODE_WORKTREE_NOT_FOUND = "worktree_not_found"
CODE_WORKTREE_MISSING = "worktree_missing"
CODE_UNMANAGED_WORKTREE = "unmanaged_worktree"
CODE_WORKTREE_FOLDER_MISSING = "worktree_folder_missing"
CODE_WORKTREE_BUSY = "worktree_busy"
CODE_TARGET_BRANCH_UNKNOWN = "target_branch_unknown"
CODE_DETACHED_SOURCE = "detached_source"
CODE_TARGET_NOT_CHECKED_OUT = "target_not_checked_out"
CODE_TARGET_DIRTY = "target_dirty"
CODE_TARGET_UNTRACKED_FILES = "target_untracked_files"
CODE_UNSAFE_REPO_CONFIG = diff_mod.CODE_UNSAFE_REPO_CONFIG
CODE_UNSAFE_GITATTRIBUTES = "unsafe_gitattributes"
CODE_BRANCH_CHANGED = "branch_changed"
CODE_NOTHING_TO_MERGE = "nothing_to_merge"
CODE_MERGE_CONFLICT = "merge_conflict"
CODE_MERGE_FAILED = "merge_failed"
CODE_COMMIT_FAILED = "commit_failed"
CODE_MERGE_ABORT_FAILED = "merge_abort_failed"
CODE_MISSING_GIT_IDENTITY = "missing_git_identity"

WORKTREE_FOLDER_MISSING_MESSAGE = service_common.WORKTREE_FOLDER_MISSING_MESSAGE

# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------

class SupervisorMergeError(service_common.SupervisorServiceError):
    """`SupervisorServiceError` that can carry extra payload keys.

    Used for `merge_conflict`, where the owner also needs the conflicting paths
    without the message turning into an unreadable wall of text.
    """

    def __init__(
        self,
        status: int | HTTPStatus,
        message: str,
        *,
        code: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status, message, code=code)
        self.extra = dict(extra or {})

    def to_payload(self) -> dict[str, Any]:
        payload = super().to_payload()
        for key, value in self.extra.items():
            payload.setdefault(key, value)
        return payload


def _error(
    status: int | HTTPStatus,
    message: str,
    *,
    code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> SupervisorMergeError:
    return SupervisorMergeError(status, message, code=code, extra=extra)


def _blocker(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": redact_text(message)}
