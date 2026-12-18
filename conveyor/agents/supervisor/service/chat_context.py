from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.transcript_store import get_transcript_store, session_identity

from .common import (
    SUPERVISOR_CHAT_PREFIX,
    SUPERVISOR_DURABLE_PREFIX,
    WEB_CHANNEL,
    WEB_OPERATOR_ID,
    is_enabled,
)
from .git_paths import (
    _run_git,
)
from .store import (
    _connect,
)

log = logging.getLogger("conveyor.supervisor_service")

# ---------------------------------------------------------------------------
# Supervisor-bound chat session resolution & read-only context
# ---------------------------------------------------------------------------

def is_supervisor_session_id(session_id: Any) -> bool:
    if not isinstance(session_id, str):
        return False
    s = session_id.strip()
    return s.startswith(SUPERVISOR_CHAT_PREFIX) or s.startswith(SUPERVISOR_DURABLE_PREFIX)


def resolve_supervisor_chat_session(
    settings: Any,
    session_or_chat_id: str,
) -> dict[str, Any] | None:
    """Resolve a `supwt-*` or `web:web-console:supwt-*` session back to its
    verified `(repo, worktree)` binding. Returns `None` if disabled, unknown,
    or if the underlying git repository/worktree no longer exists.
    """
    if not is_enabled(settings) or not isinstance(session_or_chat_id, str):
        return None
    raw = session_or_chat_id.strip()
    if raw.startswith(f"{WEB_CHANNEL}:{WEB_OPERATOR_ID}:"):
        source_chat_id = raw[len(f"{WEB_CHANNEL}:{WEB_OPERATOR_ID}:"):]
    else:
        source_chat_id = raw
    if not source_chat_id.startswith(SUPERVISOR_CHAT_PREFIX):
        return None
    durable_id = session_identity(WEB_CHANNEL, source_chat_id, WEB_OPERATOR_ID)

    conn = _connect(settings)
    try:
        row = conn.execute(
            """SELECT w.id AS wt_id, w.repo_id, w.canonical_path AS wt_path,
                      w.managed, w.chat_session_id,
                      r.name AS repo_name, r.canonical_path AS repo_path
               FROM supervisor_worktrees w
               JOIN supervisor_repositories r ON r.id = w.repo_id
               WHERE w.chat_session_id = ?""",
            (durable_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None

    repo_path = str(row["repo_path"])
    wt_path = str(row["wt_path"])
    if not Path(repo_path).is_dir() or not Path(wt_path).is_dir():
        return None
    if not ags.repo_is_git_dir(repo_path) or not ags.is_git_worktree(wt_path):
        return None
    is_main = wt_path == repo_path
    if not is_main and not ags.registered_worktree_of(repo_path, wt_path):
        return None

    branch = ""
    head = ""
    br_proc = _run_git(settings, wt_path, ["symbolic-ref", "--short", "-q", "HEAD"], timeout=4.0)
    if br_proc.returncode == 0 and br_proc.stdout.strip():
        branch = br_proc.stdout.strip()
    hd_proc = _run_git(settings, wt_path, ["rev-parse", "--verify", "-q", "HEAD"], timeout=4.0)
    if hd_proc.returncode == 0 and hd_proc.stdout.strip():
        head = hd_proc.stdout.strip()

    managed = False
    if not is_main and bool(row["managed"]):
        ok_m, _ = ags.validate_worktree(settings, repo_path, wt_path)
        managed = bool(ok_m)

    return {
        "session_id": durable_id,
        "source_chat_id": source_chat_id,
        "repo_id": str(row["repo_id"]),
        "repo_name": str(row["repo_name"]),
        "repo_path": repo_path,
        "worktree_id": str(row["wt_id"]),
        "worktree_path": wt_path,
        "branch": branch or "detached",
        "head": head,
        "is_main": is_main,
        "managed": managed,
    }


def build_supervisor_chat_context(settings: Any, binding: dict[str, Any]) -> str:
    """Build a concise, read-only repository/worktree snapshot for coordinator chat."""
    wt_path = str(binding["worktree_path"])
    status_lines = "(clean)"
    st = _run_git(settings, wt_path, ["status", "--short", "--untracked-files=normal"], timeout=4.0)
    if st.returncode == 0 and st.stdout.strip():
        lines = st.stdout.strip().splitlines()[:25]
        status_lines = "\n".join(lines)

    log_lines = "(none)"
    lg = _run_git(settings, wt_path, ["log", "-n", "5", "--oneline"], timeout=4.0)
    if lg.returncode == 0 and lg.stdout.strip():
        log_lines = "\n".join(lg.stdout.strip().splitlines()[:5])

    mode_desc = (
        "managed worktree (eligible for explicit task dispatch)"
        if binding.get("managed")
        else "read-only worktree (main or unmanaged; operator must create/select a managed worktree before dispatching writes)"
    )
    return redact_text(
        "Supervisor Workspace Context (verified backend binding):\n"
        f"- Repository: {binding['repo_name']} ({binding['repo_path']})\n"
        f"- Worktree: {wt_path}\n"
        f"- Branch: {binding['branch']}\n"
        f"- HEAD SHA: {binding.get('head') or 'unknown'}\n"
        f"- Worktree Mode: {mode_desc}\n"
        f"- Git Status (read-only snapshot):\n{status_lines}\n"
        f"- Recent Commits:\n{log_lines}"
    )
