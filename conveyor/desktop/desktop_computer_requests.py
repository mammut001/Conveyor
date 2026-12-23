"""desktop_computer_requests.py — P5.6 Direct Computer Use task store.

Mirrors desktop_observe_requests.py: a file-backed, cross-process
request store under ``codex_memory_root/state``. Each *task* is a
goal-driven run of the Codex action loop; each *step* is one
action the Mac desktop agent must execute via the local Cua driver.

Safety invariants (see docs/desktop_security.md):
- No typed text is ever stored raw. ``redact_computer_action`` strips
  the ``text`` / ``keys`` payload before it touches this store.
- Step results are validated against an allow-list; any forbidden
  field (raw ocr, window title, base64, png bytes, secrets) is
  rejected so logs/state can never leak desktop content.
- Direct mode is opt-in and TTL-bounded; ``is_direct_mode_active``
  is the single gate the executor consults before running a task.
"""
from __future__ import annotations

import json
import hashlib
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conveyor.core.config import Settings
from conveyor.desktop.desktop_computer_policy import (
    _ALLOWLIST_EXEMPT_ACTIONS,
    _HARD_BLOCKED_KEYWORDS,
    _LOGIN_PASSWORD_KEYWORDS,
    _SPACED_LETTERS,
    _ZERO_WIDTH,
    _blocked_keywords,
    _normalize_for_keywords,
    action_enforces_app_allowlist,
    check_app_allowlist_blocklist,
    contains_blocked_keyword,
    is_action_allowed,
    normalize_action,
    redact_computer_action,
    validate_ax_fields,
)
from conveyor.desktop.desktop_computer_results import (
    BROWSER_PAGE_STATES,
    RESULT_ALLOWED_FIELDS,
    RESULT_FORBIDDEN_FIELDS,
    _BLANK_TITLES,
    _BLANK_TOKENS,
    _ELEMENT_HINT_LABEL_MAX,
    _ELEMENT_HINT_MAX,
    _ELEMENT_HINT_ROLE_MAX,
    _ELEMENT_HINT_TOKEN_MAX,
    _ERROR_TOKENS,
    _LOADING_TOKENS,
    _RESULT_SHORT_STRING_LIMITS,
    _WINDOW_APP_MAX,
    _WINDOW_LIST_MAX,
    _WINDOW_TITLE_MAX,
    _clean_element_hints,
    _clean_windows,
    browser_page_state_from_title,
    validate_computer_result,
)
from conveyor.desktop.desktop_computer_session import (
    COMPUTER_SESSION_MAX_AGE_SECONDS,
    _SCREENSHOT_ID,
    _SESSION_THREAD,
    clear_computer_session,
    computer_session_path,
    load_computer_session,
    safe_screenshot_id,
    save_computer_session,
)
from conveyor.desktop.desktop_computer_util import (
    _iso_z,
    _parse_iso,
    _truncate_text,
    _utc_now,
)
from conveyor.core.file_lock import file_lock

_lock = threading.Lock()


ALLOWED_STATUSES = frozenset({
    "pending", "claimed", "completed", "failed", "expired", "cancelled",
})

TASK_ALLOWED_STATUSES = frozenset({
    "running", "done", "stopped", "blocked", "error",
})

DEFAULT_ARM_TTL_MINUTES = 30

def computer_requests_path(settings: Settings) -> Path:
    return settings.codex_memory_root / "state" / "desktop_computer_requests.json"


def computer_requests_lock_path(settings: Settings) -> Path:
    return settings.codex_memory_root / "state" / "desktop_computer_requests.lock"


def _new_task_id(now: datetime | None = None) -> str:
    ts = _utc_now(now).strftime("%Y%m%dT%H%M%SZ")
    return f"ctsk_{ts}_{uuid.uuid4().hex[:8]}"


def _new_step_id(now: datetime | None = None) -> str:
    ts = _utc_now(now).strftime("%Y%m%dT%H%M%SZ")
    return f"cstp_{ts}_{uuid.uuid4().hex[:8]}"


def _idempotency_digest(value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# ---- load / save ------------------------------------------------------------

def _load_unlocked(settings: Settings) -> dict[str, dict]:
    path = computer_requests_path(settings)
    if not path.exists():
        return {"tasks": {}, "arm": {}}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {"tasks": {}, "arm": {}}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"tasks": {}, "arm": {}}
        data.setdefault("tasks", {})
        data.setdefault("arm", {})
        return data
    except Exception:
        return {"tasks": {}, "arm": {}}


# The web console polls computer status every few seconds and the store keeps
# every past task with its step log (about 1 MB on production). A "quiet" store
# (nothing armed, no running task, no unfinished step) cannot change by the clock
# alone, only by a write, so while the file's signature is the one last seen
# quiet, the expiry pass, the active-task lookup and the arm countdown skip
# parsing it. The signature is taken under the file lock writers hold.
_QUIET_SIGNATURE: dict[str, tuple[int, int, int]] = {}


def _file_signature(settings: Settings) -> tuple[int, int, int] | None:
    try:
        st = computer_requests_path(settings).stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _store_is_quiet(store: dict[str, dict]) -> bool:
    arm = store.get("arm") or {}
    if isinstance(arm, dict) and arm.get("active"):
        return False
    for record in (store.get("tasks") or {}).values():
        if not isinstance(record, dict):
            continue
        if record.get("status") == "running":
            return False
        for step in (record.get("steps") or {}).values():
            if isinstance(step, dict) and step.get("status") not in ("completed", "failed", "cancelled", "expired"):
                return False
    return True


def _known_quiet(settings: Settings) -> bool:
    sig = _file_signature(settings)
    return sig is not None and _QUIET_SIGNATURE.get(str(computer_requests_path(settings))) == sig


def _save_unlocked(settings: Settings, store: dict[str, dict]) -> None:
    path = computer_requests_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except Exception:
        pass
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    payload = json.dumps(store, indent=2, sort_keys=True) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, path)


def load_computer_store(settings: Settings) -> dict[str, dict]:
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            return _load_unlocked(settings)


def save_computer_store(settings: Settings, store: dict[str, dict]) -> None:
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            _save_unlocked(settings, store)


# ---- direct-mode arming -----------------------------------------------------

def arm_direct_mode(settings: Settings, ttl_minutes: int | None = None) -> dict:
    """Arm direct (hands-free) mode for a TTL. Returns {ok, ...}.

    Requires both CONVEYOR_COMPUTER_USE_ENABLED and
    CONVEYOR_COMPUTER_DIRECT_ENABLED. USE alone only unlocks status /
    read-only readiness, not arming or action execution.
    """
    if not settings.conveyor_computer_use_enabled:
        return {
            "ok": False,
            "error": "computer_use_disabled",
            "message": "CONVEYOR_COMPUTER_USE_ENABLED 未开启。",
        }
    if not settings.conveyor_computer_direct_enabled:
        return {
            "ok": False,
            "error": "computer_direct_disabled",
            "message": "CONVEYOR_COMPUTER_DIRECT_ENABLED 未开启。",
        }
    if ttl_minutes is None or ttl_minutes <= 0:
        ttl_minutes = DEFAULT_ARM_TTL_MINUTES
    now = _utc_now()
    expires = now + timedelta(minutes=ttl_minutes)
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            # Do not re-arm direct computer use while a human owns the GUI.
            from conveyor.desktop.human_takeover import takeover_blocks_automation
            if takeover_blocks_automation(settings):
                return {"ok": False, "error": "human_takeover_active"}
            store = _load_unlocked(settings)
            store["arm"] = {
                "active": True,
                "armed_at": _iso_z(now),
                "expires_at": _iso_z(expires),
                "ttl_minutes": int(ttl_minutes),
            }
            _save_unlocked(settings, store)
    return {
        "ok": True,
        "expires_at": _iso_z(expires),
        "ttl_minutes": int(ttl_minutes),
    }


def disarm_direct_mode(settings: Settings) -> dict:
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            store["arm"] = {}
            _save_unlocked(settings, store)
    return {"ok": True}


def is_direct_mode_active(settings: Settings, now: datetime | None = None) -> bool:
    """True when hands-free mode is permitted.

    Requires both USE and DIRECT enabled. Then either:
    (1) ``CONVEYOR_COMPUTER_ALWAYS_DIRECT=true`` (no arm needed), or
    (2) a non-expired arm record.

    ALWAYS_DIRECT alone never bypasses a missing DIRECT_ENABLED flag.
    """
    if not settings.conveyor_computer_use_enabled:
        return False
    if not settings.conveyor_computer_direct_enabled:
        return False
    if settings.conveyor_computer_always_direct:
        return True
    return _arm_active_unlocked(settings, now)


def direct_mode_source(settings: Settings, now: datetime | None = None) -> str | None:
    """Return 'always' | 'armed' | None describing why direct mode is on."""
    if not settings.conveyor_computer_use_enabled:
        return None
    if not settings.conveyor_computer_direct_enabled:
        return None
    if settings.conveyor_computer_always_direct:
        return "always"
    if _arm_active_unlocked(settings, now):
        return "armed"
    return None


def _arm_active_unlocked(settings: Settings, now: datetime | None = None) -> bool:
    store = _load_unlocked(settings)
    arm = store.get("arm") or {}
    if not isinstance(arm, dict) or not arm.get("active"):
        return False
    expires_at = _parse_iso(arm.get("expires_at"))
    if expires_at is None:
        return False
    return _utc_now(now) <= expires_at


def arm_remaining_seconds(settings: Settings, now: datetime | None = None) -> int:
    if _known_quiet(settings):
        return 0
    store = _load_unlocked(settings)
    arm = store.get("arm") or {}
    if not isinstance(arm, dict) or not arm.get("active"):
        return 0
    expires_at = _parse_iso(arm.get("expires_at"))
    if expires_at is None:
        return 0
    delta = (expires_at - _utc_now(now)).total_seconds()
    return max(0, int(delta))


# ---- task lifecycle ---------------------------------------------------------

HOST_SCOPE = "default"


def task_scope(task: object) -> str:
    """Desktop a task acts on: the host's, or ``agent:<id>`` for an agent's own.

    It is also the takeover-lease scope, so a human on one desktop pauses
    only the work aimed at that desktop.
    """
    scope = task.get("takeover_scope") if isinstance(task, dict) else None
    return scope if isinstance(scope, str) and scope else HOST_SCOPE


def x11_node_id(scope: str) -> str:
    """Node name of the in-process executor for an agent desktop."""
    return f"x11:{scope}"


def create_computer_task(
    settings: Settings,
    goal: str,
    *,
    direct_mode: bool,
    max_steps: int,
    max_seconds: int,
    operator_id: str = "",
    chat_id: str = "",
    channel: str = "",
    idempotency_key: str = "",
    retry_of: str | None = None,
    single_active: bool = False,
) -> dict:
    if not settings.conveyor_computer_use_enabled:
        return {
            "ok": False,
            "error": "computer_use_disabled",
            "message": "CONVEYOR_COMPUTER_USE_ENABLED 未开启。",
        }
    goal = _truncate_text(goal, 2000)
    if not goal.strip():
        return {"ok": False, "error": "empty_goal", "message": "目标不能为空。"}
    now = _utc_now()
    task_id = _new_task_id(now)
    idem_digest = _idempotency_digest(idempotency_key)
    record = {
        "task_id": task_id,
        "goal": goal,
        "status": "running",
        "created_at": _iso_z(now),
        "updated_at": _iso_z(now),
        "expires_at": _iso_z(now + timedelta(seconds=max_seconds)),
        "direct_mode": bool(direct_mode),
        "operator_id": operator_id,
        "chat_id": chat_id,
        "channel": channel,
        "max_steps": int(max_steps),
        "max_seconds": int(max_seconds),
        "step_seq": 0,
        "steps": {},
        "trajectory": [],
        "summary": None,
        "blocked_reason": None,
        "idempotency_key_sha256": idem_digest,
        "retry_of": retry_of,
        "root_task_id": task_id,
        "attempt": 1,
    }
    # The conversation decides the desktop: an agent with its own display
    # works there, everything else on the shared host desktop.
    from conveyor.agents import agents
    target = agents.computer_target_for_chat(settings, channel, chat_id)
    record["takeover_scope"] = target["scope"]
    if target.get("agent_id"):
        record["agent_id"] = target["agent_id"]
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            tasks = store.setdefault("tasks", {})
            if idem_digest:
                for existing_id, existing in tasks.items():
                    if (
                        isinstance(existing, dict)
                        and existing.get("idempotency_key_sha256") == idem_digest
                    ):
                        return {
                            "ok": True,
                            "task_id": existing_id,
                            "task": dict(existing),
                            "deduplicated": True,
                        }
            if single_active:
                for existing_id, existing in tasks.items():
                    # One task at a time per desktop, not per installation.
                    if (
                        isinstance(existing, dict)
                        and existing.get("status") == "running"
                        and task_scope(existing) == record["takeover_scope"]
                    ):
                        return {
                            "ok": False,
                            "error": "computer_task_active",
                            "active_task_id": existing_id,
                            "message": f"已有 Computer Use 任务 {existing_id} 正在运行。",
                        }
            if retry_of:
                parent = tasks.get(retry_of)
                if not isinstance(parent, dict):
                    return {"ok": False, "error": "retry_task_not_found"}
                record["root_task_id"] = parent.get("root_task_id") or retry_of
                try:
                    record["attempt"] = int(parent.get("attempt") or 1) + 1
                except (TypeError, ValueError):
                    record["attempt"] = 2
            tasks[task_id] = record
            _save_unlocked(settings, store)
    return {"ok": True, "task_id": task_id, "task": dict(record)}


def retry_computer_task(
    settings: Settings,
    task_id: str,
    *,
    idempotency_key: str = "",
    operator_id: str = "",
    chat_id: str = "",
    channel: str = "",
) -> dict:
    """Create a linked fresh attempt for a terminal task.

    Previous actions are never replayed. The new loop starts from a fresh
    observation, which is the only safe resume primitive for mutable UI state.
    """
    previous = get_computer_task(settings, task_id)
    if not isinstance(previous, dict):
        return {"ok": False, "error": "task_not_found", "message": f"未找到任务 {task_id}。"}
    status = str(previous.get("status") or "")
    if status == "running":
        return {"ok": False, "error": "task_still_running", "message": "任务仍在运行，请先停止。"}
    if status == "done":
        return {"ok": False, "error": "task_already_done", "message": "任务已完成，无需重试。"}
    return create_computer_task(
        settings,
        str(previous.get("goal") or ""),
        direct_mode=True,
        max_steps=int(previous.get("max_steps") or settings.conveyor_computer_max_steps),
        max_seconds=int(previous.get("max_seconds") or settings.conveyor_computer_max_seconds),
        operator_id=operator_id or str(previous.get("operator_id") or ""),
        chat_id=chat_id or str(previous.get("chat_id") or ""),
        channel=channel or str(previous.get("channel") or ""),
        idempotency_key=idempotency_key,
        retry_of=task_id,
        single_active=True,
    )


def get_computer_task(settings: Settings, task_id: str) -> dict | None:
    # A task may outlive the executor process. Reconcile its deadline before
    # returning it so loop polling and /computer_log never expose stale
    # ``running`` state indefinitely.
    expire_old_computer(settings)
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            record = store.get("tasks", {}).get(task_id)
            return dict(record) if isinstance(record, dict) else None


def get_active_task(settings: Settings) -> dict | None:
    """Return the single running task, if any (single-operator model)."""
    expire_old_computer(settings)
    if _known_quiet(settings):
        return None
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            for record in store.get("tasks", {}).values():
                if isinstance(record, dict) and record.get("status") == "running":
                    return dict(record)
    return None


def set_task_status(
    settings: Settings,
    task_id: str,
    status: str,
    *,
    summary: str | None = None,
    blocked_reason: str | None = None,
    only_if_running: bool = False,
) -> dict:
    if status not in TASK_ALLOWED_STATUSES:
        return {"ok": False, "error": "invalid_status"}
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            record = store.get("tasks", {}).get(task_id)
            if not isinstance(record, dict):
                return {"ok": False, "error": "task_not_found"}
            if only_if_running and record.get("status") != "running":
                return {
                    "ok": False,
                    "error": "task_not_running",
                    "status": record.get("status"),
                    "task": dict(record),
                }
            record["status"] = status
            record["updated_at"] = _iso_z(_utc_now())
            if summary is not None:
                record["summary"] = _truncate_text(summary, 2000)
            if blocked_reason is not None:
                record["blocked_reason"] = _truncate_text(blocked_reason, 500)
            _save_unlocked(settings, store)
    return {"ok": True, "task": dict(record)}


def cancel_computer_task(settings: Settings, task_id: str, reason: str = "operator_stop") -> dict:
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            record = store.get("tasks", {}).get(task_id)
            if not isinstance(record, dict):
                return {"ok": False, "error": "task_not_found"}
            if record.get("status") != "running":
                return {"ok": False, "error": "invalid_status", "status": record.get("status")}
            record["status"] = "stopped"
            record["blocked_reason"] = _truncate_text(reason, 500)
            record["updated_at"] = _iso_z(_utc_now())
            # Mark any pending/claimed steps as cancelled.
            for step in record.get("steps", {}).values():
                if isinstance(step, dict) and step.get("status") in ("pending", "claimed"):
                    step["status"] = "cancelled"
                    step["updated_at"] = _iso_z(_utc_now())
                    _redact_stored_action(step)
            _save_unlocked(settings, store)
    return {"ok": True, "task": dict(record)}


def append_trajectory(settings: Settings, task_id: str, entry: dict) -> dict:
    """Append a redacted trajectory entry: timestamp, action, result."""
    if not isinstance(entry, dict):
        return {"ok": False, "error": "bad_entry"}
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            record = store.get("tasks", {}).get(task_id)
            if not isinstance(record, dict):
                return {"ok": False, "error": "task_not_found"}
            entry = dict(entry)
            ts = entry.setdefault("ts", _iso_z(_utc_now()))
            
            # Calculate step index before appending
            step_idx = len(record.setdefault("trajectory", []))
            
            record["trajectory"].append(entry)
            record["updated_at"] = _iso_z(_utc_now())
            _save_unlocked(settings, store)
            
            # Write JSONL log to disk (private dirs 0700, file 0600).
            try:
                import json
                from pathlib import Path
                computer_dir = Path(settings.codex_memory_root) / "computer"
                traj_dir = computer_dir / "trajectories"
                traj_dir.mkdir(parents=True, exist_ok=True)
                for d in (computer_dir, traj_dir):
                    try:
                        os.chmod(d, 0o700)
                    except OSError:
                        pass
                traj_file = traj_dir / f"{task_id}.jsonl"

                line_obj = {
                    "timestamp": ts,
                    "task_id": task_id,
                    "step": step_idx,
                    "screenshot_id": entry.get("screenshot_id"),
                    "screenshot_hash": entry.get("screenshot_hash"),
                    "action_type": entry.get("action_type"),
                    "redacted_args": entry.get("action_redacted"),
                    "result_status": "ok" if entry.get("result_ok") else "fail",
                    "error": entry.get("error"),
                    "duration_ms": entry.get("duration_ms", 0),
                }

                with open(traj_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line_obj, ensure_ascii=False) + "\n")
                try:
                    os.chmod(traj_file, 0o600)
                except OSError:
                    pass
            except Exception:
                pass
    return {"ok": True}


def list_recent_computer_tasks(settings: Settings, *, limit: int = 5) -> list[dict]:
    expire_old_computer(settings)
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            items: list[tuple[datetime, str, dict]] = []
            for task_id, record in store.get("tasks", {}).items():
                created = _parse_iso(record.get("created_at"))
                if created is None:
                    created = datetime.min.replace(tzinfo=timezone.utc)
                items.append((created, task_id, record))
            items.sort(key=lambda item: item[0], reverse=True)
            results = []
            for _, task_id, record in items[: max(0, limit)]:
                entry = dict(record)
                entry["task_id"] = task_id
                results.append(entry)
            return results


# ---- step lifecycle ---------------------------------------------------------

def create_computer_step(settings: Settings, task_id: str, action: dict) -> dict:
    """Create a pending step for ``action``. Returns {ok, step, ...}."""
    action = action if isinstance(action, dict) else {"action": "unknown"}
    now = _utc_now()
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            record = store.get("tasks", {}).get(task_id)
            if not isinstance(record, dict):
                return {"ok": False, "error": "task_not_found"}
            # This is the final control-plane gate before an action is queued.
            # claim_computer_step repeats the check at the desktop-node edge.
            from conveyor.desktop.human_takeover import takeover_blocks_automation
            if takeover_blocks_automation(settings, task_scope(record)):
                return {"ok": False, "error": "human_takeover_active"}
            if record.get("status") != "running":
                return {"ok": False, "error": "task_not_running", "status": record.get("status")}
            seq = int(record.get("step_seq", 0)) + 1
            record["step_seq"] = seq
            step_id = _new_step_id(now)
            step = {
                "step_id": step_id,
                "seq": seq,
                "task_id": task_id,
                # The pending step must carry the real action until the
                # Mac agent claims it; claim_computer_step redacts the
                # stored copy before returning to the caller.
                "action": dict(action),
                "action_redacted": redact_computer_action(action),
                "status": "pending",
                "created_at": _iso_z(now),
                "updated_at": _iso_z(now),
                "expires_at": _iso_z(now + timedelta(seconds=record.get("max_seconds", 600))),
                "claimed_at": None,
                "result": None,
                "error": None,
            }
            record.setdefault("steps", {})[step_id] = step
            _save_unlocked(settings, store)
    return {"ok": True, "step_id": step_id, "step": dict(step)}


def _redact_stored_action(step: dict) -> None:
    """A step that will never run must not keep typed text on disk.

    Only claiming used to redact the stored action, so steps cancelled by a
    takeover or left to expire kept their plaintext (possibly a password).
    """
    action = step.get("action")
    if isinstance(action, dict):
        step["action"] = redact_computer_action(action)


def cancel_pending_computer_steps(
    settings: Settings, reason: str = "human_takeover_active", *, scope: str = HOST_SCOPE,
) -> int:
    """Cancel queued actions when a human takes ownership of a desktop.

    Only steps aimed at that desktop (``scope``) are touched.

    A pending action was planned against the pre-takeover screen. Replaying it
    after the operator finishes could click/type into a different page, so it
    must be discarded and replaced by a fresh observe.
    """
    reason = _truncate_text(reason or "human_takeover_active", 128)
    changed = 0
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            now = _iso_z(_utc_now())
            for record in store.get("tasks", {}).values():
                if not isinstance(record, dict) or task_scope(record) != scope:
                    continue
                for step in (record.get("steps") or {}).values():
                    if not isinstance(step, dict) or step.get("status") != "pending":
                        continue
                    step["status"] = "cancelled"
                    step["updated_at"] = now
                    step["error"] = reason
                    _redact_stored_action(step)
                    changed += 1
            if changed:
                _save_unlocked(settings, store)
    return changed


def cancel_pending_computer_step(
    settings: Settings,
    task_id: str,
    step_id: str,
    reason: str = "human_takeover_active",
) -> bool:
    """Cancel one unclaimed stale action without interrupting an in-flight one."""
    reason = _truncate_text(reason or "human_takeover_active", 128)
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            step, found_task_id = _find_step_unlocked(store, step_id)
            if step is None or found_task_id != task_id or step.get("status") != "pending":
                return False
            step["status"] = "cancelled"
            step["updated_at"] = _iso_z(_utc_now())
            step["error"] = reason
            _redact_stored_action(step)
            _save_unlocked(settings, store)
            return True


def has_claimed_computer_steps(settings: Settings, *, scope: str = HOST_SCOPE) -> bool:
    """Return whether an action on that desktop is already in flight."""
    expire_old_computer(settings)
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            return any(
                isinstance(step, dict) and step.get("status") == "claimed"
                for record in store.get("tasks", {}).values()
                if isinstance(record, dict) and task_scope(record) == scope
                for step in (record.get("steps") or {}).values()
            )


def claim_computer_step(settings: Settings, step_id: str, node_id: str) -> dict:
    node_id = (node_id or "").strip()
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            step, task_id = _find_step_unlocked(store, step_id)
            if step is None:
                return {"ok": False, "error": "step_not_found"}
            scope = task_scope(store.get("tasks", {}).get(task_id))
            # A step for an agent's desktop is executed in-process on that
            # display. The host's desktop node must never run it, and nothing
            # else may run the host's.
            is_x11_node = node_id.startswith("x11:")
            if (is_x11_node and scope == HOST_SCOPE) or (scope != HOST_SCOPE and node_id != x11_node_id(scope)):
                return {"ok": False, "error": "wrong_node"}
            # The loop's lease check alone is not enough: a pending step may
            # be claimed by the desktop node after takeover begins.
            from conveyor.desktop.human_takeover import takeover_blocks_automation
            if takeover_blocks_automation(settings, scope):
                return {"ok": False, "error": "human_takeover_active"}
            if step.get("status") != "pending":
                return {"ok": False, "error": "invalid_status", "status": step.get("status")}
            # Capture the real action for delivery to the Mac, then
            # redact the stored copy so plaintext never lingers on the VPS.
            real_action = step.get("action")
            step["status"] = "claimed"
            step["updated_at"] = _iso_z(_utc_now())
            step["claimed_at"] = _iso_z(_utc_now())
            step["action"] = redact_computer_action(real_action)
            _save_unlocked(settings, store)
    # Return the *real* action so the agent can actually execute it.
    returned = dict(step)
    returned["action"] = real_action
    return {"ok": True, "step": returned, "task_id": task_id}


def complete_computer_step(settings: Settings, step_id: str, node_id: str, result: dict) -> dict:
    validated = validate_computer_result(result)
    if validated is None:
        return {"ok": False, "error": "invalid_result", "message": "结果含不允许的字段。"}
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            step, task_id = _find_step_unlocked(store, step_id)
            if step is None:
                return {"ok": False, "error": "step_not_found"}
            if step.get("status") != "claimed":
                return {"ok": False, "error": "invalid_status", "status": step.get("status")}
            step["status"] = "completed"
            step["updated_at"] = _iso_z(_utc_now())
            step["result"] = validated
            step["error"] = None
            _save_unlocked(settings, store)
    return {"ok": True, "step": dict(step), "task_id": task_id}


def fail_computer_step(
    settings: Settings,
    step_id: str,
    node_id: str,
    error: str,
    message: str | None = None,
) -> dict:
    error = _truncate_text(error or "step_failed", 128)
    safe_message = _truncate_text(message or "", 500) if message else None
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            step, task_id = _find_step_unlocked(store, step_id)
            if step is None:
                return {"ok": False, "error": "step_not_found"}
            if step.get("status") != "claimed":
                return {"ok": False, "error": "invalid_status", "status": step.get("status")}
            step["status"] = "failed"
            step["updated_at"] = _iso_z(_utc_now())
            step["error"] = error
            if safe_message:
                step["error_message"] = safe_message
            step["result"] = None
            _save_unlocked(settings, store)
    return {"ok": True, "step": dict(step), "task_id": task_id}


def _find_step_unlocked(store: dict[str, dict], step_id: str) -> tuple[dict | None, str | None]:
    for task_id, record in store.get("tasks", {}).items():
        if not isinstance(record, dict):
            continue
        step = record.get("steps", {}).get(step_id)
        if isinstance(step, dict):
            return step, task_id
    return None, None


def list_pending_computer_steps(settings: Settings, *, limit: int = 1) -> list[dict]:
    """Return pending steps (oldest first), each annotated with task_id."""
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            store = _load_unlocked(settings)
            pending: list[tuple[datetime, str, dict, str]] = []
            for task_id, record in store.get("tasks", {}).items():
                # This list is what the host's desktop node polls; steps for
                # an agent's own desktop are not its to run.
                if not isinstance(record, dict) or task_scope(record) != HOST_SCOPE:
                    continue
                for step_id, step in record.get("steps", {}).items():
                    if not isinstance(step, dict):
                        continue
                    if step.get("status") != "pending":
                        continue
                    created = _parse_iso(step.get("created_at"))
                    if created is None:
                        created = datetime.min.replace(tzinfo=timezone.utc)
                    pending.append((created, step_id, step, task_id))
            pending.sort(key=lambda item: item[0])
            results = []
            for _, step_id, step, task_id in pending[: max(0, limit)]:
                entry = {
                    "step_id": step_id,
                    "task_id": task_id,
                    "seq": step.get("seq"),
                    "status": step.get("status"),
                    "created_at": step.get("created_at"),
                    "expires_at": step.get("expires_at"),
                    "action_redacted": step.get("action_redacted") or redact_computer_action(step.get("action") or {}),
                }
                results.append(entry)
            return results


def expire_old_computer(settings: Settings, now: datetime | None = None) -> int:
    """Expire stale arms, tasks, and steps. Returns number of changes."""
    changed = 0
    current = _utc_now(now)
    if _known_quiet(settings):
        return 0
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            signature = _file_signature(settings)
            store = _load_unlocked(settings)
            # arm
            arm = store.get("arm") or {}
            if isinstance(arm, dict) and arm.get("active"):
                expires_at = _parse_iso(arm.get("expires_at"))
                if expires_at is not None and current > expires_at:
                    store["arm"] = {}
                    changed += 1
            # A dead executor cannot run the loop's in-process max-seconds
            # guard, so expire the parent task as well as its steps.
            for record in store.get("tasks", {}).values():
                if not isinstance(record, dict):
                    continue
                task_expired = False
                if record.get("status") == "running":
                    task_expires_at = _parse_iso(record.get("expires_at"))
                    if task_expires_at is not None and current > task_expires_at:
                        record["status"] = "stopped"
                        record["blocked_reason"] = "max_seconds reached"
                        record["updated_at"] = _iso_z(current)
                        changed += 1
                        task_expired = True
                for step in record.get("steps", {}).values():
                    if not isinstance(step, dict):
                        continue
                    if step.get("status") in ("completed", "failed", "cancelled", "expired"):
                        continue
                    expires_at = _parse_iso(step.get("expires_at"))
                    if task_expired or (expires_at is not None and current > expires_at):
                        step["status"] = "expired"
                        step["updated_at"] = _iso_z(current)
                        _redact_stored_action(step)
                        changed += 1
            if changed:
                _save_unlocked(settings, store)
            elif signature is not None and _store_is_quiet(store):
                _QUIET_SIGNATURE[str(computer_requests_path(settings))] = signature
    return changed


def clear_all_computer_state(settings: Settings) -> None:
    """Test helper: wipe tasks + arm."""
    with _lock:
        with file_lock(computer_requests_lock_path(settings)):
            _save_unlocked(settings, {"tasks": {}, "arm": {}})
