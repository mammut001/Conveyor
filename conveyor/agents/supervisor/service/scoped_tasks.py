from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
from collections import OrderedDict
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate
from conveyor.core.transcript_store import get_transcript_store, session_identity

from .common import (
    MAX_CRITERIA_CHARS,
    MAX_EXEC_OUTPUT_PREVIEW_CHARS,
    MAX_GOAL_CHARS,
    MAX_MODEL_CHARS,
    MAX_REASON_CHARS,
    MAX_REQUEST_ID_CHARS,
    SUPERVISOR_CHAT_PREFIX,
    SupervisorServiceError,
    WEB_CHANNEL,
    WEB_OPERATOR_ID,
    WORKTREE_FOLDER_MISSING_MESSAGE,
    _INFLIGHT_STATES,
    _MODEL_NAME_RE,
    _OVERRIDABLE_ROLES,
    _UI_EXPOSED_EXECUTORS,
    _utc_now,
    require_enabled,
)
from .discussion import (
    capture_discussion_snapshot,
)
from .git_paths import (
    _canonical_internal_path,
    _canonicalize_user_path,
    _run_git,
    _validate_id_token,
)
from .repositories import (
    _format_repository,
    _get_repo_row,
)
from .store import (
    _connect,
)
from .worktrees import (
    _sync_repo_worktrees,
)

log = logging.getLogger("conveyor.supervisor_service")

# Serializes request_id lookup + task creation + request row insert within this
# process because supervisor_task_requests and supervisor_tasks live in separate
# SQLite files.
_REQUEST_ID_LOCK = threading.Lock()

# Bounded LRU cache for redacted execution-output previews keyed by
# (canonical_path, st_mtime_ns, st_size, st_ino).
_EXEC_PREVIEW_CACHE_MAX = 256
_EXEC_PREVIEW_CACHE_LOCK = threading.Lock()
_EXEC_PREVIEW_CACHE: OrderedDict[tuple[str, int, int, int], str] = OrderedDict()

# ---------------------------------------------------------------------------
# Scoped Tasks (Create, Dispatch, List, Detail, Cancel)
# ---------------------------------------------------------------------------

def _resolve_repo_and_worktree(
    settings: Any,
    *,
    repo_id: Any = None,
    worktree_id: Any = None,
    legacy_repo_path: Any = None,
    legacy_worktree_path: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if repo_id or worktree_id:
        if not repo_id or not worktree_id:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "请同时选择仓库和工作目录",
                code="missing_scope",
            )
        repo_row = _get_repo_row(settings, str(repo_id))
        wid = _validate_id_token(worktree_id, "worktree_id")
        synced = _sync_repo_worktrees(settings, repo_row)
        wt = next((item for item in synced if item["id"] == wid), None)
        if wt is None:
            # Distinguish cross-repo mismatch (400) from unknown worktree (404)
            conn = _connect(settings)
            try:
                other = conn.execute(
                    "SELECT repo_id FROM supervisor_worktrees WHERE id = ?",
                    (wid,),
                ).fetchone()
            finally:
                conn.close()
            if other is not None:
                raise SupervisorServiceError(
                    HTTPStatus.BAD_REQUEST,
                    "这个工作目录不属于选择的仓库",
                    code="scope_mismatch",
                )
            raise SupervisorServiceError(
                HTTPStatus.NOT_FOUND,
                f"worktree not found: {wid}",
                code="worktree_not_found",
            )
        if repo_row.get("archived_at") and str(repo_row["archived_at"]).strip():
            raise SupervisorServiceError(
                HTTPStatus.CONFLICT,
                "这个项目已经归档了，先恢复再开始。",
                code="repository_archived",
            )
        return _format_repository(settings, repo_row), wt

    if legacy_repo_path and legacy_worktree_path:
        canon_repo = _canonicalize_user_path(legacy_repo_path, "repo_path")
        canon_wt = _canonicalize_user_path(legacy_worktree_path, "worktree_path")
        conn = _connect(settings)
        try:
            row = conn.execute(
                "SELECT * FROM supervisor_repositories WHERE canonical_path = ?",
                (canon_repo,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "请先注册这个仓库，再新建任务",
                code="unregistered_repository",
            )
        repo_dict = dict(row)
        if repo_dict.get("archived_at") and str(repo_dict["archived_at"]).strip():
            raise SupervisorServiceError(
                HTTPStatus.CONFLICT,
                "这个项目已经归档了，先恢复再开始。",
                code="repository_archived",
            )
        repo_fmt = _format_repository(settings, repo_dict)
        wt = next((w for w in repo_fmt["worktrees"] if w["path"] == canon_wt), None)
        if wt is None:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "这个工作目录不属于已注册的仓库",
                code="invalid_worktree",
            )
        return repo_fmt, wt

    raise SupervisorServiceError(
        HTTPStatus.BAD_REQUEST,
        "请选择仓库和工作目录",
        code="missing_scope",
    )


def _lookup_scope_ids_by_paths(settings: Any) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """Return `(repo_path -> repo_id, wt_path -> (repo_id, wt_id))` for safe task view enrichment."""
    conn = _connect(settings)
    try:
        repos = {
            str(r["canonical_path"]): str(r["id"])
            for r in conn.execute("SELECT id, canonical_path FROM supervisor_repositories").fetchall()
        }
        wts = {
            str(w["canonical_path"]): (str(w["repo_id"]), str(w["id"]))
            for w in conn.execute("SELECT id, repo_id, canonical_path FROM supervisor_worktrees").fetchall()
        }
        return repos, wts
    finally:
        conn.close()


def _enrich_task_dict(
    settings: Any,
    task: dict[str, Any],
    *,
    path_maps: tuple[dict[str, str], dict[str, tuple[str, str]]] | None = None,
    include_changed_files: bool = False,
    canon: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    out = dict(task)
    meta = dict(out.get("metadata") or {})
    if out.get("error"):
        out["error"] = redact_text(str(out["error"]))
    canon_fn = _canonical_internal_path if canon is None else canon

    if not meta.get("repo_id") or not meta.get("worktree_id"):
        repo_map, wt_map = path_maps or _lookup_scope_ids_by_paths(settings)
        canon_rp = canon_fn(str(out.get("repo_path") or ""))
        canon_wp = canon_fn(str(out.get("worktree_path") or ""))
        if not meta.get("repo_id") and canon_rp in repo_map:
            meta["repo_id"] = repo_map[canon_rp]
        if not meta.get("worktree_id") and canon_wp in wt_map:
            rid, wid = wt_map[canon_wp]
            meta.setdefault("repo_id", rid)
            meta["worktree_id"] = wid

    if include_changed_files and "changed_files" not in meta:
        wp = _canonical_internal_path(str(out.get("worktree_path") or ""))
        base_sha = str(out.get("base_sha") or "").strip()
        if wp and Path(wp).is_dir() and ags.is_git_worktree(wp):
            changed: list[str] = []
            if base_sha:
                diff = _run_git(settings, wp, ["diff", "--name-only", base_sha], timeout=4.0)
                if diff.returncode == 0:
                    changed.extend(ln.strip() for ln in diff.stdout.splitlines() if ln.strip())
            untracked = _run_git(settings, wp, ["ls-files", "--others", "--exclude-standard"], timeout=4.0)
            if untracked.returncode == 0:
                for ln in untracked.stdout.splitlines():
                    clean_ln = ln.strip()
                    if clean_ln and clean_ln not in changed:
                        changed.append(clean_ln)
            meta["changed_files"] = changed[:100]

    out["metadata"] = meta
    return out


def create_scoped_task(settings: Any, body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Create a validated `pending_dispatch` task without starting execution.
    Idempotent on `request_id` when payload matches.
    """
    require_enabled(settings)
    raw_goal = body.get("goal")
    if not isinstance(raw_goal, str):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "请填写要做什么",
            code="invalid_goal",
        )
    goal = raw_goal.strip()
    if not goal or len(goal) > MAX_GOAL_CHARS:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"目标长度需要在 1-{MAX_GOAL_CHARS} 个字符之间",
            code="invalid_goal",
        )

    raw_criteria = body.get("acceptance_criteria")
    acceptance_criteria = ""
    if raw_criteria is not None:
        if not isinstance(raw_criteria, str):
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "完成标准需要是文字",
                code="invalid_acceptance_criteria",
            )
        acceptance_criteria = raw_criteria.strip()
        if len(acceptance_criteria) > MAX_CRITERIA_CHARS:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"完成标准长度不能超过 {MAX_CRITERIA_CHARS} 个字符",
                code="invalid_acceptance_criteria",
            )

    raw_request_id = body.get("request_id")
    request_id = ""
    if raw_request_id is not None and str(raw_request_id).strip():
        request_id = _validate_id_token(raw_request_id, "request_id")
        if len(request_id) > MAX_REQUEST_ID_CHARS:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"请求编号长度不能超过 {MAX_REQUEST_ID_CHARS} 个字符",
                code="invalid_request_id",
            )

    repo, wt = _resolve_repo_and_worktree(
        settings,
        repo_id=body.get("repo_id"),
        worktree_id=body.get("worktree_id"),
        legacy_repo_path=body.get("repo_path"),
        legacy_worktree_path=body.get("worktree_path"),
    )

    if wt["is_main"] or not wt["managed"]:
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "任务只能在新建的工作目录里跑；主仓库和外部工作目录是只读的",
            code="unmanaged_worktree",
        )

    if bool(wt.get("missing")) or str(wt.get("state") or "") == "missing":
        # The folder is gone (branch and commits are not): say the one thing that
        # helps instead of the generic "this path is not a git worktree".
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            WORKTREE_FOLDER_MISSING_MESSAGE,
            code="worktree_folder_missing",
        )

    ok_wt, reason_wt = ags.validate_worktree(settings, repo["path"], wt["path"])
    if not ok_wt:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"这个工作目录没有通过检查：{reason_wt}",
            code="invalid_worktree",
        )

    raw_session_id = body.get("session_id")
    if raw_session_id is not None and str(raw_session_id).strip():
        if not isinstance(raw_session_id, str):
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "会话编号需要是文字",
                code="invalid_session",
            )
        supplied_sid = raw_session_id.strip()
        if supplied_sid.startswith(SUPERVISOR_CHAT_PREFIX):
            supplied_sid = session_identity(WEB_CHANNEL, supplied_sid, WEB_OPERATOR_ID)
        if supplied_sid != wt["chat_session_id"]:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "会话编号和选择的仓库/工作目录不一致",
                code="session_mismatch",
            )

    payload_digest = hashlib.sha256(
        json.dumps(
            [repo["id"], wt["id"], goal, acceptance_criteria],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    with _REQUEST_ID_LOCK if request_id else contextlib.nullcontext():
        if request_id:
            conn = _connect(settings)
            try:
                existing_req = conn.execute(
                    "SELECT * FROM supervisor_task_requests WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
            finally:
                conn.close()
            if existing_req is not None:
                if str(existing_req["payload_sha256"]) != payload_digest:
                    raise SupervisorServiceError(
                        HTTPStatus.CONFLICT,
                        "这个请求编号已经用过，而且参数不一样",
                        code="request_id_conflict",
                    )
                existing_task = ags.get_task(settings, str(existing_req["task_id"]))
                if existing_task is not None:
                    return _enrich_task_dict(settings, existing_task), False

        if wt["locked"] or ags.has_active_task_for_worktree(settings, wt["path"]):
            raise SupervisorServiceError(
                HTTPStatus.CONFLICT,
                "这个工作目录已经有任务在跑，或者还锁着",
                code="worktree_locked",
            )

        meta: dict[str, Any] = {
            "repo_id": repo["id"],
            "repo_name": repo["name"],
            "worktree_id": wt["id"],
            "session_id": wt["chat_session_id"],
        }
        if acceptance_criteria:
            meta["acceptance_criteria"] = acceptance_criteria
        if request_id:
            meta["request_id"] = request_id

        # Server-side snapshot of verified worktree chat discussion (never taken from browser body)
        meta["discussion_snapshot"] = capture_discussion_snapshot(settings, wt["chat_session_id"])

        branch_for_task = "" if wt["branch"] == "detached" else wt["branch"]
        try:
            task = ags.create_task(
                settings,
                goal=goal,
                repo_path=repo["path"],
                worktree_path=wt["path"],
                branch=branch_for_task,
                base_sha=wt["head"],
                metadata=meta,
            )
        except (ags.SupervisorStateError, ags.SupervisorLockError) as exc:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                code="task_create_failed",
            ) from exc

        if request_id:
            now = _utc_now()
            conn = _connect(settings)
            try:
                conn.execute("BEGIN IMMEDIATE")
                race_row = conn.execute(
                    "SELECT * FROM supervisor_task_requests WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                if race_row is not None:
                    conn.rollback()
                    if str(race_row["payload_sha256"]) != payload_digest:
                        raise SupervisorServiceError(
                            HTTPStatus.CONFLICT,
                            "这个请求编号已经用过，而且参数不一样",
                            code="request_id_conflict",
                        )
                    winner = ags.get_task(settings, str(race_row["task_id"]))
                    if winner is not None:
                        return _enrich_task_dict(settings, winner), False
                else:
                    conn.execute(
                        """INSERT INTO supervisor_task_requests
                           (request_id, repo_id, worktree_id, task_id, payload_sha256, created_at)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (request_id, repo["id"], wt["id"], task["id"], payload_digest, now),
                    )
                    conn.commit()
            except SupervisorServiceError:
                raise
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    return _enrich_task_dict(settings, task), True


def _sanitize_role_overrides(raw_roles: Any) -> dict[str, dict[str, Any]] | None:
    """Strictly validate client role overrides: ONLY `executor` and `model` on
    `analyst` / `implementer` / `reviewer`. Reject any attempt to override
    `tools`, `location`, or permission flags.
    """
    if raw_roles is None:
        return None
    if not isinstance(raw_roles, dict):
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "角色设置的格式不对",
            code="invalid_role_override",
        )
    allowed_executors = {name for name, _ in _UI_EXPOSED_EXECUTORS}
    cleaned: dict[str, dict[str, Any]] = {}
    for role_name, spec in raw_roles.items():
        if role_name not in _OVERRIDABLE_ROLES:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"角色 {role_name} 不能在页面上改",
                code="invalid_role_override",
            )
        if isinstance(spec, str):
            exec_name = spec.strip()
            model_val: str | None = None
        elif isinstance(spec, dict):
            forbidden_keys = set(spec.keys()) - {"executor", "model"}
            if forbidden_keys:
                raise SupervisorServiceError(
                    HTTPStatus.BAD_REQUEST,
                    f"角色 {role_name} 里有不能改的项："
                    f"{', '.join(sorted(str(k) for k in forbidden_keys))}",
                    code="invalid_role_override",
                )
            raw_exec = spec.get("executor")
            if not isinstance(raw_exec, str) or not raw_exec.strip():
                raise SupervisorServiceError(
                    HTTPStatus.BAD_REQUEST,
                    f"请为角色 {role_name} 选择执行者",
                    code="invalid_role_override",
                )
            exec_name = raw_exec.strip()
            raw_model = spec.get("model")
            if raw_model is None or raw_model == "":
                model_val = None
            elif isinstance(raw_model, str):
                m_clean = raw_model.strip()
                if not m_clean:
                    model_val = None
                else:
                    if len(m_clean) > MAX_MODEL_CHARS or m_clean.startswith("-") or not _MODEL_NAME_RE.match(m_clean):
                        raise SupervisorServiceError(
                            HTTPStatus.BAD_REQUEST,
                            f"角色 {role_name} 的模型名称不正确",
                            code="invalid_model",
                        )
                    model_val = m_clean
            else:
                raise SupervisorServiceError(
                    HTTPStatus.BAD_REQUEST,
                    f"角色 {role_name} 的模型名称需要是文字，或者留空",
                    code="invalid_model",
                )
        else:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"角色 {role_name} 的设置格式不对",
                code="invalid_role_override",
            )

        if exec_name not in allowed_executors:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"执行者 {exec_name} 不能用于角色 {role_name}",
                code="invalid_executor",
            )
        role_out: dict[str, Any] = {"executor": exec_name}
        if model_val is not None:
            role_out["model"] = model_val
        cleaned[role_name] = role_out
    return cleaned or None


def dispatch_scoped_task(
    server: Any,
    settings: Any,
    task_id: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    """Validate, durably queue (`queue_task`), and wake the server-owned worker."""
    from .worker import ensure_server_worker
    require_enabled(settings)
    tid = _validate_id_token(task_id, "task_id")
    task = ags.get_task(settings, tid)
    if task is None:
        raise SupervisorServiceError(
            HTTPStatus.NOT_FOUND,
            f"找不到这个任务（{tid}）",
            code="task_not_found",
        )

    # Reject browser attempts to mutate worktree_path or repo_path at dispatch time.
    for immutable_field in ("repo_path", "worktree_path"):
        if immutable_field in body and body[immutable_field] is not None:
            supplied = _canonicalize_user_path(body[immutable_field], immutable_field)
            if supplied != _canonical_internal_path(str(task.get(immutable_field) or "")):
                raise SupervisorServiceError(
                    HTTPStatus.BAD_REQUEST,
                    "开始执行时不能改仓库或工作目录",
                    code="immutable_scope",
                )

    repo_path = _canonical_internal_path(str(task.get("repo_path") or ""))
    wt_path = _canonical_internal_path(str(task.get("worktree_path") or ""))
    if not repo_path or not wt_path:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            "这个任务没有绑定仓库或工作目录",
            code="invalid_worktree",
        )
    if wt_path == repo_path:
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "不能直接在主仓库上跑任务，请先新建一个工作目录",
            code="unmanaged_worktree",
        )
    ok_wt, reason_wt = ags.validate_worktree(settings, repo_path, wt_path)
    if not ok_wt:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            f"这个工作目录没有通过检查：{reason_wt}",
            code="invalid_worktree",
        )

    # Verify worktree is marked managed in our registry when registered.
    conn = _connect(settings)
    try:
        wt_row = conn.execute(
            "SELECT repo_id, managed FROM supervisor_worktrees WHERE canonical_path = ?",
            (wt_path,),
        ).fetchone()
        if wt_row is not None:
            repo_archived = conn.execute(
                "SELECT archived_at FROM supervisor_repositories WHERE id = ?",
                (wt_row["repo_id"],),
            ).fetchone()
        else:
            repo_archived = conn.execute(
                "SELECT archived_at FROM supervisor_repositories WHERE canonical_path = ?",
                (repo_path,),
            ).fetchone()
    finally:
        conn.close()
    if repo_archived is not None and repo_archived["archived_at"] and str(repo_archived["archived_at"]).strip():
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "这个项目已经归档了，先恢复再开始。",
            code="repository_archived",
        )
    if wt_row is not None and not bool(wt_row["managed"]):
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            "不能在别人的工作目录上派发任务，请选自己新建的工作目录",
            code="unmanaged_worktree",
        )

    raw_criteria = body.get("acceptance_criteria")
    acceptance_criteria = ""
    if raw_criteria is not None:
        if not isinstance(raw_criteria, str) or len(raw_criteria.strip()) > MAX_CRITERIA_CHARS:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"完成标准需要是文字，且不超过 {MAX_CRITERIA_CHARS} 个字符",
                code="invalid_acceptance_criteria",
            )
        acceptance_criteria = raw_criteria.strip()

    sanitized_roles = _sanitize_role_overrides(body.get("roles"))

    state = str(task.get("state") or "")
    if state in _INFLIGHT_STATES:
        # Idempotent retry: already queued or running; ensure worker is awake and return 202.
        ensure_server_worker(server, settings, wake=True)
        return _enrich_task_dict(settings, task)

    if state in ags.TERMINAL_STATES:
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            f"这个任务已经结束了（{state}）",
            code="task_terminal",
        )

    try:
        queued = ags.queue_task(
            settings,
            tid,
            worktree_path=wt_path,
            branch=str(task.get("branch") or "") or None,
            acceptance_criteria=acceptance_criteria,
            roles=sanitized_roles,
        )
    except ags.SupervisorLockError as exc:
        raise SupervisorServiceError(
            HTTPStatus.CONFLICT,
            str(exc),
            code="worktree_locked",
        ) from exc
    except ags.SupervisorStateError as exc:
        raise SupervisorServiceError(
            HTTPStatus.BAD_REQUEST,
            str(exc),
            code="dispatch_rejected",
        ) from exc

    ensure_server_worker(server, settings, wake=True)
    return _enrich_task_dict(settings, queued)


def list_scoped_tasks(
    settings: Any,
    *,
    repo_id: str | None = None,
    worktree_id: str | None = None,
    state: str | None = None,
) -> list[dict[str, Any]]:
    require_enabled(settings)
    clean_state: str | None = None
    if state:
        clean_state = state.strip()
        if clean_state not in ags.TASK_STATES:
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                f"不知道的筛选状态：{clean_state}",
                code="invalid_state",
            )

    repo_filter: dict[str, Any] | None = None
    wt_filter: dict[str, Any] | None = None
    if repo_id:
        repo_filter = _get_repo_row(settings, repo_id)
    if worktree_id:
        wid = _validate_id_token(worktree_id, "worktree_id")
        conn = _connect(settings)
        try:
            row = conn.execute(
                "SELECT * FROM supervisor_worktrees WHERE id = ?",
                (wid,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise SupervisorServiceError(
                HTTPStatus.NOT_FOUND,
                f"找不到这个工作目录（{wid}）",
                code="worktree_not_found",
            )
        wt_filter = dict(row)
        if repo_filter is not None and str(wt_filter["repo_id"]) != str(repo_filter["id"]):
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "这个工作目录不属于选择的仓库",
                code="scope_mismatch",
            )

    raw_tasks = ags.list_tasks(settings, state=clean_state, limit=200)
    path_maps = _lookup_scope_ids_by_paths(settings)
    canon_cache: dict[str, str] = {}

    def _canon(raw: str) -> str:
        cached = canon_cache.get(raw)
        if cached is None:
            cached = _canonical_internal_path(raw)
            canon_cache[raw] = cached
        return cached

    filtered: list[dict[str, Any]] = []
    for t in raw_tasks:
        enriched = _enrich_task_dict(settings, t, path_maps=path_maps, canon=_canon)
        meta = enriched.get("metadata") or {}
        if repo_filter is not None:
            t_repo_id = meta.get("repo_id")
            if t_repo_id:
                if t_repo_id != str(repo_filter["id"]):
                    continue
            elif _canon(str(enriched.get("repo_path") or "")) != str(repo_filter["canonical_path"]):
                continue
        if wt_filter is not None:
            t_wt_id = meta.get("worktree_id")
            if t_wt_id:
                if t_wt_id != str(wt_filter["id"]):
                    continue
            elif _canon(str(enriched.get("worktree_path") or "")) != str(wt_filter["canonical_path"]):
                continue
        filtered.append(enriched)
    return filtered


def _safe_read_execution_output(settings: Any, result_path: str) -> str | None:
    if not result_path:
        return None
    mem_root = getattr(settings, "codex_memory_root", "") or ""
    if not mem_root:
        return None
    state_root = Path(_canonical_internal_path(str(mem_root))) / "state"
    allowed_roots = (
        state_root / "agent_supervisor_evidence",
        state_root / "supervisor_evidence",
    )
    try:
        candidate = Path(_canonical_internal_path(result_path))
        if not any(root in candidate.parents for root in allowed_roots) or not candidate.is_file():
            return None
        st = candidate.stat()
        cache_key = (str(candidate), st.st_mtime_ns, st.st_size, st.st_ino)
        with _EXEC_PREVIEW_CACHE_LOCK:
            cached = _EXEC_PREVIEW_CACHE.get(cache_key)
            if cached is not None:
                _EXEC_PREVIEW_CACHE.move_to_end(cache_key)
                return cached
        raw = candidate.read_text(encoding="utf-8", errors="replace")
        preview = truncate(redact_text(raw), MAX_EXEC_OUTPUT_PREVIEW_CHARS)
        with _EXEC_PREVIEW_CACHE_LOCK:
            _EXEC_PREVIEW_CACHE[cache_key] = preview
            _EXEC_PREVIEW_CACHE.move_to_end(cache_key)
            while len(_EXEC_PREVIEW_CACHE) > _EXEC_PREVIEW_CACHE_MAX:
                _EXEC_PREVIEW_CACHE.popitem(last=False)
        return preview
    except OSError:
        return None


def _collect_task_executions(
    settings: Any,
    task: dict[str, Any],
    handoffs: list[dict[str, Any]],
    acceptance: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    tid = str(task["id"])
    direct = ags.list_executions(settings, task_id=tid, limit=100)
    by_id: dict[str, dict[str, Any]] = {str(e["execution_id"]): dict(e) for e in direct}

    # Backwards-compatible only when executions explicitly match this task's
    # handoff or acceptance evidence paths. Unbound rows (task_id="") without
    # matching evidence are strictly excluded; never guess or reassign by timestamp.
    evidence_paths: set[str] = set()
    for h in handoffs:
        ep = str(h.get("evidence_path") or "").strip()
        if ep and ep != "coordinator":
            evidence_paths.add(_canonical_internal_path(ep))
    latest_acc = ags.latest_acceptance(settings, tid)
    for acc_item in (acceptance, latest_acc):
        if isinstance(acc_item, dict):
            ep = str(acc_item.get("evidence_path") or "").strip()
            if ep:
                evidence_paths.add(_canonical_internal_path(ep))

    if evidence_paths:
        for ex in ags.list_executions(settings, limit=200):
            eid = str(ex["execution_id"])
            if eid in by_id:
                continue
            ex_tid = str(ex.get("task_id") or "").strip()
            if ex_tid and ex_tid != tid:
                continue
            ex_ep = _canonical_internal_path(str(ex.get("evidence_path") or ""))
            if ex_ep and ex_ep in evidence_paths:
                by_id[eid] = dict(ex)

    items = sorted(by_id.values(), key=lambda x: str(x.get("started_at") or ""))
    formatted: list[dict[str, Any]] = []
    for ex in items:
        item = dict(ex)
        item["id"] = str(ex["execution_id"])
        if item.get("error"):
            item["error"] = redact_text(str(item["error"]))
        output_preview = _safe_read_execution_output(settings, str(ex.get("result_path") or ""))
        if output_preview is not None:
            item["output"] = output_preview
        formatted.append(item)
    return formatted


def get_scoped_task(settings: Any, task_id: str) -> dict[str, Any]:
    require_enabled(settings)
    tid = _validate_id_token(task_id, "task_id")
    task = ags.get_task(settings, tid)
    if task is None:
        raise SupervisorServiceError(
            HTTPStatus.NOT_FOUND,
            f"task not found: {tid}",
            code="task_not_found",
        )
    enriched = _enrich_task_dict(settings, task, include_changed_files=True)
    handoffs = ags.list_handoffs(settings, tid)
    for h in handoffs:
        if h.get("summary"):
            h["summary"] = redact_text(str(h["summary"]))
    raw_acceptance = ags.effective_acceptance(settings, tid)
    acceptance = raw_acceptance
    if isinstance(acceptance, dict) and acceptance.get("evidence"):
        acceptance = dict(acceptance)
        acceptance["evidence"] = redact_text(str(acceptance["evidence"]))
    executions = _collect_task_executions(settings, enriched, handoffs, acceptance)
    enriched["handoffs"] = handoffs
    enriched["acceptance"] = acceptance
    enriched["executions"] = executions
    enriched["summary"] = redact_text(ags.summary(settings, tid, acceptance=raw_acceptance))
    return enriched


def get_task_diff(settings: Any, task_id: str) -> dict[str, Any]:
    """Read-only diff of one task: `base_sha` -> current managed-worktree content.

    Covers committed + staged + unstaged changes plus untracked text files.
    Imported lazily because `supervisor_diff` builds on this module's canonical
    path / error helpers.
    """
    require_enabled(settings)
    from conveyor.agents import supervisor_diff as diff_mod

    tid = _validate_id_token(task_id, "task_id")
    task = ags.get_task(settings, tid)
    if task is None:
        raise SupervisorServiceError(
            HTTPStatus.NOT_FOUND,
            f"task not found: {tid}",
            code="task_not_found",
        )
    meta = task.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
    payload = diff_mod.build_worktree_diff(
        settings,
        worktree_path=task.get("worktree_path") or "",
        base_sha=str(task.get("base_sha") or ""),
        fallback_base_sha=str(meta.get("queued_target_sha") or ""),
    )
    return {"task_id": tid, **payload}


def cancel_scoped_task(
    server: Any,
    settings: Any,
    task_id: str,
    *,
    reason: Any = None,
) -> dict[str, Any]:
    from .worker import _worker_manager_for_server
    require_enabled(settings)
    tid = _validate_id_token(task_id, "task_id")
    task = ags.get_task(settings, tid)
    if task is None:
        raise SupervisorServiceError(
            HTTPStatus.NOT_FOUND,
            f"task not found: {tid}",
            code="task_not_found",
        )
    clean_reason = "手动取消"
    if reason is not None:
        if not isinstance(reason, str):
            raise SupervisorServiceError(
                HTTPStatus.BAD_REQUEST,
                "原因需要是文字",
                code="invalid_reason",
            )
        stripped = reason.strip()[:MAX_REASON_CHARS]
        if stripped:
            clean_reason = redact_text(stripped)

    mgr = _worker_manager_for_server(server)
    if mgr is not None:
        mgr.cancel_flow(settings, tid, reason=clean_reason)
    else:
        try:
            ags.cancel_task(settings, tid, reason=clean_reason)
        except ags.SupervisorStateError as exc:
            raise SupervisorServiceError(HTTPStatus.BAD_REQUEST, str(exc)) from exc

    return get_scoped_task(settings, tid)


# ---------------------------------------------------------------------------
# Deployments (honest capability & backwards-compatible read-only listing)
# ---------------------------------------------------------------------------

def list_scoped_deployments(settings: Any, *, task_id: str | None = None) -> list[dict[str, Any]]:
    require_enabled(settings)
    tid: str | None = None
    if task_id:
        tid = _validate_id_token(task_id, "task_id")
    raw_items = ags.list_deployments(settings, task_id=tid, limit=50)
    sanitized: list[dict[str, Any]] = []
    for dep in raw_items:
        d = dict(dep)
        raw_stages = d.get("stages")
        if isinstance(raw_stages, list):
            clean_stages = []
            for st in raw_stages:
                if not isinstance(st, dict):
                    continue
                st_copy = dict(st)
                if st_copy.get("detail"):
                    st_copy["detail"] = redact_text(str(st_copy["detail"]))
                clean_stages.append(st_copy)
            d["stages"] = clean_stages
        sanitized.append(d)
    return sanitized


def start_scoped_deployment(settings: Any, body: dict[str, Any]) -> dict[str, Any]:
    require_enabled(settings)
    _ = body
    raise SupervisorServiceError(
        HTTPStatus.CONFLICT,
        "这台机器上还没有配置远程执行节点，暂时不能启动。",
        code="deployment_unconfigured",
    )
