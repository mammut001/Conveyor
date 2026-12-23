from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from conveyor.core.redaction import SECRET_VALUE_PATTERNS, redact_text, truncate

from .child_env import (
    _child_env,
)
from .evidence import (
    _sanitize_argv_for_evidence,
    write_evidence,
)
from .executions import (
    _LIVE,
    _LiveHandle,
    _execution_row,
    _register_spawned_execution,
    _update_execution,
)
from .locks import (
    _clear_lock_writer_if_matches,
    _clear_lock_writer_spawning,
    lock_release_safe,
    release_worktree_lock,
)
from .models import (
    ExecutionResult,
    MAX_STORED_OUTPUT_CHARS,
    SupervisorStateError,
    TERMINAL_STATES,
    _validate_role_policy,
    current_execution_context,
    reason_or,
)
from .process import (
    _pgid_alive,
    _process_identity,
    kill_process_group,
    runtime_owner_id,
)
from .snapshot import (
    _sha256,
    target_identity,
)
from .store import (
    _canonical_path,
    _connect,
    _evidence_root,
    _root,
    _utc_now,
)
from .tasks import (
    task_cancelled,
)
from .worktree import (
    is_git_worktree,
    validate_worktree,
)

log = logging.getLogger("agent_supervisor")

OUTPUT_BYTE_LIMIT = 4 * 1024 * 1024
PI_RAW_STDOUT_LIMIT = 512 * 1024 * 1024
_TASK_STATE_READ_GRACE_SECONDS = 60.0
_EXECUTION_WRITE_RETRY_DELAYS = (0.05, 0.15)


class _CancelProbe:
    """Calls task_cancelled, tolerating transient sqlite3.Error until grace expires."""

    def __init__(self, settings: Any, task_id: str) -> None:
        self._settings = settings
        self._task_id = task_id
        self._fail_since: float | None = None
        self.error: sqlite3.Error | None = None

    def __call__(self) -> bool:
        if not self._task_id:
            return False
        try:
            cancelled = bool(task_cancelled(self._settings, self._task_id))
        except sqlite3.Error as exc:
            now = time.monotonic()
            if self._fail_since is None:
                self._fail_since = now
                log.warning(
                    "supervisor: transient sqlite3 error reading task state for %s: %s",
                    self._task_id,
                    exc,
                )
            elif now - self._fail_since > _TASK_STATE_READ_GRACE_SECONDS:
                self.error = exc
            return False
        self._fail_since = None
        return cancelled


def _update_execution_with_retry(settings: Any, execution_id: str, **kwargs: Any) -> None:
    """Retry terminal execution updates on transient sqlite3.Error."""
    for delay in _EXECUTION_WRITE_RETRY_DELAYS:
        try:
            _update_execution(settings, execution_id, **kwargs)
            return
        except sqlite3.Error as exc:
            log.warning(
                "supervisor: sqlite3 error updating execution %s, retrying: %s",
                execution_id,
                exc,
            )
            time.sleep(delay)
    _update_execution(settings, execution_id, **kwargs)


def _build_argv_for_spawn(argv_builder: Any, role: RoleConfig, cwd: str | None) -> list[str]:
    try:
        sig = inspect.signature(argv_builder)
        pos_params = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(pos_params) >= 2:
            return list(argv_builder(role, cwd))
    except (TypeError, ValueError):
        pass
    return list(argv_builder(role))


async def _pump_stdin(stdin: asyncio.StreamWriter | None, payload: bytes) -> None:
    if stdin is None:
        return
    chunk_size = 32_768
    try:
        mv = memoryview(payload)
        offset = 0
        total = len(payload)
        while offset < total:
            end = min(offset + chunk_size, total)
            stdin.write(mv[offset:end])
            await stdin.drain()
            offset = end
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stdin.close()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(stdin.wait_closed(), timeout=0.05)


def _record_stream_limit(
    limit_info: dict[str, Any],
    limit_event: asyncio.Event,
    *,
    stream_name: str,
    byte_count: int,
    limit_kind: str,
    limit_bytes: int,
) -> None:
    if not limit_info.get("exceeded"):
        limit_info["exceeded"] = True
        limit_info["stream"] = stream_name
        limit_info["bytes"] = byte_count
        limit_info["limit_kind"] = limit_kind
        limit_info["limit_bytes"] = limit_bytes
    limit_event.set()


def _format_output_limit_error(limit_info: dict[str, Any], byte_cap: int) -> str:
    stream = str(limit_info.get("stream") or "output")
    kind = str(limit_info.get("limit_kind") or "output")
    limit_bytes = int(limit_info.get("limit_bytes") or byte_cap)
    if kind == "raw":
        return f"{stream} exceeded raw output byte limit ({limit_bytes} bytes); process group killed"
    if kind == "retained":
        return f"{stream} exceeded retained output byte limit ({limit_bytes} bytes); process group killed"
    if kind == "line":
        return f"{stream} line exceeded output byte limit ({limit_bytes} bytes); process group killed"
    return f"{stream} exceeded output byte limit ({limit_bytes} bytes); process group killed"


async def _read_stream_bounded(
    stream: asyncio.StreamReader | None,
    *,
    byte_limit: int,
    limit_event: asyncio.Event,
    limit_info: dict[str, Any],
    stream_name: str,
    line_filter: Callable[[bytes], bool] | None = None,
    raw_byte_limit: int | None = None,
) -> tuple[bytes, int]:
    """Incrementally read a stream and enforce a strict byte cap while running.

    When ``line_filter`` is provided, reads NDJSON line by line (with a per-line
    ceiling matching the active byte limit), retains only lines for which
    ``line_filter(line)`` returns True under ``byte_limit``, and enforces an
    optional ``raw_byte_limit`` safety cap on total raw bytes read.
    """
    if stream is None:
        return b"", 0
    buf = bytearray()
    total_read = 0
    if line_filter is None:
        while True:
            chunk = await stream.read(65_536)
            if not chunk:
                break
            total_read += len(chunk)
            remaining_cap = byte_limit - len(buf)
            if remaining_cap > 0:
                buf.extend(chunk[:remaining_cap])
            if total_read > byte_limit:
                _record_stream_limit(
                    limit_info,
                    limit_event,
                    stream_name=stream_name,
                    byte_count=total_read,
                    limit_kind="output",
                    limit_bytes=byte_limit,
                )
                break
        return bytes(buf), total_read

    retained_read = 0
    line_limit = byte_limit if raw_byte_limit is None else min(byte_limit, raw_byte_limit)
    while True:
        try:
            line = await stream.readline()
        except (ValueError, asyncio.LimitOverrunError):
            _record_stream_limit(
                limit_info,
                limit_event,
                stream_name=stream_name,
                byte_count=total_read + line_limit + 1,
                limit_kind="raw" if raw_byte_limit is not None and raw_byte_limit < byte_limit else "line",
                limit_bytes=line_limit,
            )
            break
        if not line:
            break
        total_read += len(line)
        if len(line) > line_limit:
            _record_stream_limit(
                limit_info,
                limit_event,
                stream_name=stream_name,
                byte_count=total_read,
                limit_kind="raw" if raw_byte_limit is not None and raw_byte_limit < byte_limit else "line",
                limit_bytes=line_limit,
            )
            break
        if raw_byte_limit is not None and total_read > raw_byte_limit:
            _record_stream_limit(
                limit_info,
                limit_event,
                stream_name=stream_name,
                byte_count=total_read,
                limit_kind="raw",
                limit_bytes=raw_byte_limit,
            )
            break
        if line_filter(line):
            retained_read += len(line)
            remaining_cap = byte_limit - len(buf)
            if remaining_cap > 0:
                buf.extend(line[:remaining_cap])
            if retained_read > byte_limit:
                _record_stream_limit(
                    limit_info,
                    limit_event,
                    stream_name=stream_name,
                    byte_count=retained_read,
                    limit_kind="retained",
                    limit_bytes=byte_limit,
                )
                break
    return bytes(buf), total_read


def _abort_proc_transports(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None:
        return
    for stream_attr in ("stdin", "stdout", "stderr"):
        obj = getattr(proc, stream_attr, None)
        proto = getattr(obj, "_protocol", None)
        if proto is not None:
            waiter = getattr(proto, "_drain_waiter", None)
            if waiter is not None and waiter.done() and not waiter.cancelled():
                with contextlib.suppress(BaseException):
                    _ = waiter.exception()
            waiters = getattr(proto, "_drain_waiters", None)
            if isinstance(waiters, dict):
                for w in tuple(waiters.values()):
                    if w is not None and w.done() and not w.cancelled():
                        with contextlib.suppress(BaseException):
                            _ = w.exception()
        tr = getattr(obj, "_transport", None) or getattr(obj, "transport", None)
        if tr is not None:
            tr_proto = getattr(tr, "_protocol", None)
            if tr_proto is not None:
                tr_waiter = getattr(tr_proto, "_drain_waiter", None)
                if tr_waiter is not None and tr_waiter.done() and not tr_waiter.cancelled():
                    with contextlib.suppress(BaseException):
                        _ = tr_waiter.exception()
            if hasattr(tr, "abort"):
                with contextlib.suppress(Exception):
                    tr.abort()
            with contextlib.suppress(Exception):
                tr.close()
    proc_tr = getattr(proc, "_transport", None)
    if proc_tr is not None:
        pipe_writers = getattr(proc_tr, "_pipe_writers", None)
        if isinstance(pipe_writers, dict):
            for pw in tuple(pipe_writers.values()):
                pw_proto = getattr(pw, "_protocol", None)
                if pw_proto is not None:
                    pw_waiter = getattr(pw_proto, "_drain_waiter", None)
                    if pw_waiter is not None and pw_waiter.done() and not pw_waiter.cancelled():
                        with contextlib.suppress(BaseException):
                            _ = pw_waiter.exception()
        with contextlib.suppress(Exception):
            proc_tr.close()


def _abort_launcher_gate(gate_w: int | None) -> None:
    if gate_w is not None:
        with contextlib.suppress(OSError):
            os.close(gate_w)


def _release_launcher_gate(gate_w: int | None) -> None:
    if gate_w is not None:
        try:
            os.write(gate_w, b"G")
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(gate_w)


async def _spawn_cli(
    settings: Any,
    *,
    role: RoleConfig,
    prompt: str,
    worktree_path: str,
    timeout_seconds: int,
    argv_builder: Any,
    executors: str,
    parser: Any,
    task_id: str = "",
    context: ExecutionContext | None = None,
    pass_stdin: bool = True,
    stdin_bytes: bytes | None = None,
    allow_empty_output: bool = False,
    stdout_line_filter: Callable[[bytes], bool] | None = None,
    raw_byte_limit: int | None = None,
) -> ExecutionResult:
    """Genuine subprocess execution: explicit argv, allowlist child env, own
    process group, incremental byte-capped streams, end-to-end deadline covering
    startup + stdin drain + output reading + exit/cleanup, lingering-descendant
    detection, and durable execution tracking with cross-platform process identity.
    Cannot revive a cancelled run."""
    started = _utc_now()
    execution_id = f"ex-{os.urandom(8).hex()}"
    prompt_bytes = prompt.encode("utf-8", "replace")
    prompt_sha = _sha256(prompt_bytes)[:16]
    loop = asyncio.get_running_loop()
    effective_timeout = max(0.05, float(timeout_seconds))
    deadline = loop.time() + effective_timeout

    ctx = context or current_execution_context()
    effective_task_id = str(task_id or (ctx.task_id if ctx else "") or "").strip()
    spawn_digest = ""
    if ctx and isinstance(getattr(ctx, "metadata", None), dict) and ctx.metadata.get("discussion_digest"):
        spawn_digest = str(ctx.metadata["discussion_digest"])

    def _fail(message: str, *, cancelled_flag: bool = False, error_kind: str = "") -> ExecutionResult:
        ev: dict[str, Any] = {"meta": {"error_kind": error_kind}} if error_kind else {}
        return ExecutionResult(
            success=False,
            error=reason_or(message),
            evidence=ev,
            started_at=started,
            finished_at=_utc_now(),
            execution_id=execution_id,
            cancelled=cancelled_flag,
        )

    ok_pol, reason_pol = _validate_role_policy(role)
    if not ok_pol:
        return _fail(reason_pol)

    location = role.location
    cwd: str | None = None
    if location == "worktree":
        raw_wp = worktree_path or (ctx.worktree_path if ctx else "")
        canon_wp = _canonical_path(raw_wp)
        if not canon_wp or not Path(canon_wp).is_dir() or not is_git_worktree(canon_wp):
            return _fail(
                f"location 'worktree' requires a real git worktree directory: {worktree_path!r}"
            )
        if ctx and ctx.repo_path:
            ok_wt, reason_wt = validate_worktree(settings, ctx.repo_path, canon_wp)
            if not ok_wt:
                return _fail(reason_wt)
        cwd = canon_wp
    elif location == "control_plane":
        try:
            ctrl_dir = _root(settings) / "control_plane_workspace"
            ctrl_dir.mkdir(parents=True, exist_ok=True)
            cwd = _canonical_path(str(ctrl_dir))
        except OSError as exc:
            return _fail(f"failed to prepare control_plane workspace: {exc}")
    else:
        return _fail(f"unknown role location: {location}")

    cancel_probe = _CancelProbe(settings, effective_task_id)

    if effective_task_id and cancel_probe():
        return _fail("task cancelled before subprocess spawn", cancelled_flag=True)

    # Pre-validate and create per-task evidence bucket BEFORE child tools can run.
    evidence_bucket = effective_task_id if effective_task_id else "_adhoc"
    if "/" in evidence_bucket or "\\" in evidence_bucket or evidence_bucket in (".", ".."):
        return _fail(f"invalid evidence task bucket: {effective_task_id!r}")
    try:
        (_evidence_root(settings) / evidence_bucket).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail(f"failed to create per-task evidence directory: {exc}")

    try:
        cmd = _build_argv_for_spawn(argv_builder, role, cwd)
    except Exception as exc:
        return _fail(str(exc))
    if not cmd or any(not isinstance(a, str) for a in cmd):
        return _fail("executor produced invalid argv")

    env = _child_env(settings, executors=executors)
    use_stdin = pass_stdin and (stdin_bytes is not None or executors not in ("antigravity", "operator-validation"))
    payload_stdin = stdin_bytes if stdin_bytes is not None else (prompt_bytes if use_stdin else None)

    byte_cap = max(1024, int(OUTPUT_BYTE_LIMIT))
    raw_cap: int | None = None
    if stdout_line_filter is not None:
        raw_cap = max(1024, int(PI_RAW_STDOUT_LIMIT if raw_byte_limit is None else raw_byte_limit))
    handle = _LiveHandle(execution_id, None, effective_task_id, cwd or "", role.name)
    _LIVE[execution_id] = handle

    proc: asyncio.subprocess.Process | None = None
    pgid: int | None = None
    proc_identity = ""
    registered_in_db = False
    db_finalized = False
    writer_bound = False

    # 1. Durable cross-process pending startup reservation/fence BEFORE await spawn
    owner_id = runtime_owner_id()
    owner_pid = os.getpid()
    owner_proc_ident = _process_identity(owner_pid) or ""

    if effective_task_id and cancel_probe():
        _LIVE.pop(execution_id, None)
        return _fail("task cancelled before subprocess spawn", cancelled_flag=True)

    try:
        conn = _connect(settings)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if effective_task_id:
                t_row = conn.execute(
                    "SELECT state, metadata_json FROM supervisor_tasks WHERE id = ?",
                    (effective_task_id,),
                ).fetchone()
                if t_row is not None:
                    if t_row["state"] in TERMINAL_STATES:
                        conn.rollback()
                        _LIVE.pop(execution_id, None)
                        return _fail(f"task already terminal ({t_row['state']})", cancelled_flag=True)
                    if not spawn_digest:
                        try:
                            t_meta = json.loads(t_row["metadata_json"] or "{}")
                            if t_meta.get("discussion_digest"):
                                spawn_digest = str(t_meta["discussion_digest"])
                        except Exception:
                            pass

            initial_exec_meta: dict[str, Any] = {}
            if spawn_digest:
                initial_exec_meta["discussion_digest"] = spawn_digest

            conn.execute(
                """INSERT INTO supervisor_executions
                   (execution_id, task_id, role, executor, model, prompt_sha256,
                    pid, pgid, process_identity, owner_id, owner_pid, owner_process_identity,
                    status, started_at, finished_at, metadata_json)
                   VALUES (?,?,?,?,?,?,NULL,NULL,'',?,?,?,'spawning',?,NULL,?)""",
                (
                    execution_id,
                    effective_task_id,
                    role.name,
                    executors,
                    role.model or "",
                    prompt_sha,
                    owner_id,
                    owner_pid,
                    owner_proc_ident,
                    started,
                    json.dumps(initial_exec_meta, ensure_ascii=False),
                ),
            )
            if effective_task_id:
                conn.execute(
                    "UPDATE supervisor_locks SET writer_status = 'spawning' WHERE task_id = ?",
                    (effective_task_id,),
                )
            conn.commit()
            registered_in_db = True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception as exc:
        _LIVE.pop(execution_id, None)
        return _fail(f"failed to reserve spawning execution: {exc}")

    # 2. Gate/launcher handshake to prevent external tools writing before durable bind
    gate_r: int | None = None
    gate_w: int | None = None
    spawn_cmd = cmd
    pass_fds_tuple: tuple[int, ...] = ()
    try:
        gate_r, gate_w = os.pipe()
        launcher_code = (
            "import os, sys\n"
            "try:\n"
            "    fd = int(sys.argv[1])\n"
            "    tok = os.read(fd, 1)\n"
            "    try:\n"
            "        os.close(fd)\n"
            "    except OSError:\n"
            "        pass\n"
            "    if tok != b'G':\n"
            "        sys.exit(125)\n"
            "    os.execvp(sys.argv[2], sys.argv[2:])\n"
            "except Exception as exc:\n"
            "    sys.stderr.write(f'launcher failed: {exc}\\n')\n"
            "    sys.stderr.flush()\n"
            "    sys.exit(127)\n"
        )
        spawn_cmd = [sys.executable, "-c", launcher_code, str(gate_r), *cmd]
        pass_fds_tuple = (gate_r,)
    except Exception:
        if gate_r is not None:
            with contextlib.suppress(OSError):
                os.close(gate_r)
            gate_r = None
        if gate_w is not None:
            with contextlib.suppress(OSError):
                os.close(gate_w)
            gate_w = None
        spawn_cmd = cmd
        pass_fds_tuple = ()

    stdin_task: asyncio.Task[None] | None = None
    stdout_task: asyncio.Task[tuple[bytes, int]] | None = None
    stderr_task: asyncio.Task[tuple[bytes, int]] | None = None
    wait_task: asyncio.Task[int] | None = None

    stdout_bytes = b""
    stderr_bytes = b""
    stdout_total = 0
    stderr_total = 0
    cancelled = False
    timed_out = False
    reap_failed = False
    lingering_descendant = False
    state_read_error: sqlite3.Error | None = None
    registration_error: Exception | None = None
    limit_event = asyncio.Event()
    limit_info: dict[str, Any] = {"exceeded": False, "stream": "", "bytes": 0}

    try:
        rem_start = deadline - loop.time()
        if rem_start <= 0:
            _abort_launcher_gate(gate_w)
            gate_w = None
            if gate_r is not None:
                with contextlib.suppress(OSError):
                    os.close(gate_r)
                gate_r = None
            _LIVE.pop(execution_id, None)
            _update_execution_with_retry(
                settings,
                execution_id,
                status="timeout",
                error=f"timed out after {timeout_seconds}s before subprocess startup",
                metadata={"error_kind": "executor_timeout"},
            )
            _clear_lock_writer_spawning(settings, effective_task_id)
            return _fail(
                f"timed out after {timeout_seconds}s before subprocess startup",
                error_kind="executor_timeout",
            )

        try:
            kwargs = dict(
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE if payload_stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            if stdout_line_filter is not None:
                kwargs["limit"] = min(byte_cap, raw_cap) if raw_cap is not None else byte_cap
            if pass_fds_tuple:
                kwargs["pass_fds"] = pass_fds_tuple

            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(*spawn_cmd, **kwargs),
                timeout=rem_start,
            )
        except asyncio.TimeoutError:
            _abort_launcher_gate(gate_w)
            gate_w = None
            if gate_r is not None:
                with contextlib.suppress(OSError):
                    os.close(gate_r)
                gate_r = None
            _LIVE.pop(execution_id, None)
            _update_execution_with_retry(
                settings,
                execution_id,
                status="timeout",
                error=f"timed out after {timeout_seconds}s during subprocess startup",
                metadata={"error_kind": "executor_timeout"},
            )
            _clear_lock_writer_spawning(settings, effective_task_id)
            return _fail(
                f"timed out after {timeout_seconds}s during subprocess startup",
                error_kind="executor_timeout",
            )
        except OSError as exc:
            _abort_launcher_gate(gate_w)
            gate_w = None
            if gate_r is not None:
                with contextlib.suppress(OSError):
                    os.close(gate_r)
                gate_r = None
            _LIVE.pop(execution_id, None)
            _update_execution_with_retry(
                settings,
                execution_id,
                status="failed",
                error=f"failed to spawn executor {cmd[0]!r}: {exc}",
                metadata={"error_kind": "executor_unavailable"},
            )
            _clear_lock_writer_spawning(settings, effective_task_id)
            return _fail(
                f"failed to spawn executor {cmd[0]!r}: {exc}",
                error_kind="executor_unavailable",
            )
        finally:
            if gate_r is not None:
                with contextlib.suppress(OSError):
                    os.close(gate_r)
                gate_r = None

        pgid = proc.pid
        proc_identity = _process_identity(proc.pid) or ""
        handle.bind_process(proc, pgid=pgid, process_identity=proc_identity)

        try:
            writer_bound = _register_spawned_execution(
                settings,
                execution_id=execution_id,
                task_id=effective_task_id,
                role=role,
                executors=executors,
                prompt_sha=prompt_sha,
                pid=proc.pid,
                pgid=pgid,
                proc_identity=proc_identity,
                started=started,
                handle=handle,
            )
            registered_in_db = True
        except Exception as exc:
            registration_error = exc

        if registration_error is not None:
            _abort_launcher_gate(gate_w)
            gate_w = None
            kill_process_group(pgid)
            return _fail(f"execution registration failed: {registration_error}")

        if handle.cancel_requested or (effective_task_id and cancel_probe()):
            cancelled = True
            _abort_launcher_gate(gate_w)
            gate_w = None
            kill_process_group(pgid)
        else:
            _release_launcher_gate(gate_w)
            gate_w = None

        stdout_task = asyncio.create_task(
            _read_stream_bounded(
                proc.stdout,
                byte_limit=byte_cap,
                limit_event=limit_event,
                limit_info=limit_info,
                stream_name="stdout",
                line_filter=stdout_line_filter,
                raw_byte_limit=raw_cap,
            )
        )
        stderr_task = asyncio.create_task(
            _read_stream_bounded(
                proc.stderr,
                byte_limit=byte_cap,
                limit_event=limit_event,
                limit_info=limit_info,
                stream_name="stderr",
            )
        )
        wait_task = asyncio.create_task(proc.wait())
        if payload_stdin is not None and proc.stdin is not None and not cancelled:
            stdin_task = asyncio.create_task(_pump_stdin(proc.stdin, payload_stdin))
        elif proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()

        limit_wait_task = asyncio.create_task(limit_event.wait())
        try:
            while not cancelled:
                if handle.cancel_requested or (effective_task_id and cancel_probe()):
                    cancelled = True
                    kill_process_group(pgid)
                    break
                if limit_info["exceeded"]:
                    kill_process_group(pgid)
                    break
                if wait_task.done():
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    timed_out = True
                    kill_process_group(pgid)
                    break
                if cancel_probe.error is not None:
                    state_read_error = cancel_probe.error
                    kill_process_group(pgid)
                    break
                done, _ = await asyncio.wait(
                    {wait_task, limit_wait_task},
                    timeout=min(0.2, max(0.01, remaining)),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                _ = done
        finally:
            if not limit_wait_task.done():
                limit_wait_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await limit_wait_task

        if stdin_task is not None and not stdin_task.done():
            if cancelled or timed_out or limit_info["exceeded"] or state_read_error is not None or wait_task.done():
                stdin_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(stdin_task, timeout=0.3)

        # If leader exited normally (not cancelled/timed_out/limit_exceeded), verify
        # that stdio closes promptly and no background descendant survived in pgid.
        if not cancelled and not timed_out and not limit_info["exceeded"] and state_read_error is None and wait_task.done():
            pending_io = {t for t in (stdout_task, stderr_task) if t is not None and not t.done()}
            if pending_io:
                io_grace = min(0.2, max(0.02, deadline - loop.time()))
                await asyncio.wait(pending_io, timeout=io_grace)
                if any(not t.done() for t in pending_io):
                    lingering_descendant = True
                    kill_process_group(pgid)
            if not lingering_descendant and pgid:
                pg_state = _pgid_alive(pgid)
                if pg_state is not False:
                    for _ in range(4):
                        await asyncio.sleep(0.01)
                        pg_state = _pgid_alive(pgid)
                        if pg_state is False:
                            break
                    if pg_state is not False:
                        lingering_descendant = True
                        kill_process_group(pgid)

        # Bounded harvest of child exit + remaining buffered stdout/stderr.
        if wait_task is not None and not wait_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(wait_task), timeout=2.5)
            except asyncio.TimeoutError:
                kill_process_group(pgid, graceful=False, grace_seconds=0.2)
                try:
                    await asyncio.wait_for(asyncio.shield(wait_task), timeout=1.5)
                except asyncio.TimeoutError:
                    reap_failed = True

        for io_t in (stdout_task, stderr_task):
            if io_t is not None and not io_t.done():
                try:
                    await asyncio.wait_for(asyncio.shield(io_t), timeout=0.5)
                except asyncio.TimeoutError:
                    io_t.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await io_t

        if stdout_task is not None and stdout_task.done() and not stdout_task.cancelled():
            with contextlib.suppress(Exception):
                stdout_bytes, stdout_total = stdout_task.result()
        if stderr_task is not None and stderr_task.done() and not stderr_task.cancelled():
            with contextlib.suppress(Exception):
                stderr_bytes, stderr_total = stderr_task.result()

    except asyncio.CancelledError:
        _abort_launcher_gate(gate_w)
        gate_w = None
        if gate_r is not None:
            with contextlib.suppress(OSError):
                os.close(gate_r)
            gate_r = None
        if pgid:
            kill_process_group(pgid)
        if registered_in_db:
            with contextlib.suppress(Exception):
                _update_execution_with_retry(
                    settings,
                    execution_id,
                    status="cancelled",
                    error="execution coroutine cancelled",
                    metadata={"cancellation_requested": "coroutine_cancelled"},
                )
                db_finalized = True
        raise
    finally:
        _abort_launcher_gate(gate_w)
        gate_w = None
        if gate_r is not None:
            with contextlib.suppress(OSError):
                os.close(gate_r)
            gate_r = None
        # Always terminate & reap entire process group and clean up tasks/pipes.
        for bg_t in (stdin_task, stdout_task, stderr_task):
            if bg_t is not None and not bg_t.done():
                bg_t.cancel()
        if pgid and _pgid_alive(pgid) is not False:
            with contextlib.suppress(Exception):
                kill_process_group(pgid, graceful=True, grace_seconds=0.2)
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=1.5)
            except BaseException:
                reap_failed = True
        _abort_proc_transports(proc)
        for bg_t in (stdin_task, stdout_task, stderr_task, wait_task):
            if bg_t is not None:
                if not bg_t.done():
                    bg_t.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(bg_t, timeout=0.2)

        _LIVE.pop(execution_id, None)
        writer_provably_dead = (
            (pgid is None or _pgid_alive(pgid) is False)
            and (proc is None or proc.returncode is not None)
            and not reap_failed
        )
        if effective_task_id and writer_provably_dead:
            with contextlib.suppress(Exception):
                if pgid:
                    _clear_lock_writer_if_matches(settings, effective_task_id, pgid)
                else:
                    _clear_lock_writer_spawning(settings, effective_task_id)
                if task_cancelled(settings, effective_task_id):
                    wp_cur = _canonical_path(cwd or "")
                    if wp_cur and lock_release_safe(settings, wp_cur, effective_task_id):
                        release_worktree_lock(settings, wp_cur, effective_task_id)
        elif effective_task_id and not writer_provably_dead:
            log.warning(
                "supervisor: cannot prove writer group %s dead for task %s; lock fence preserved",
                pgid,
                effective_task_id,
            )

        if registered_in_db and not db_finalized and registration_error is not None:
            with contextlib.suppress(Exception):
                _update_execution_with_retry(
                    settings,
                    execution_id,
                    status="failed",
                    error=f"registration error: {registration_error}",
                )

    if handle.cancel_requested or (effective_task_id and cancel_probe()):
        cancelled = True

    if reap_failed or (pgid is not None and _pgid_alive(pgid) is not False):
        status_reap = "cancelled" if cancelled else ("timeout" if timed_out else "failed")
        cleanup_diag = (
            "process group could not be proven dead"
            if cancelled
            else "process group could not be proven dead after termination; writer lock preserved"
        )
        if cancelled:
            primary_reason = handle.cancel_reason or "cancel"
            if not primary_reason.lower().startswith("cancel"):
                primary_reason = f"cancel ({primary_reason})"
            err_reap = f"{primary_reason}: {cleanup_diag}"
        elif timed_out:
            primary_reason = f"timed out after {timeout_seconds}s; process group killed"
            err_reap = f"{primary_reason}; {cleanup_diag}"
        elif limit_info.get("exceeded"):
            primary_reason = _format_output_limit_error(limit_info, byte_cap)
            err_reap = f"{primary_reason}; {cleanup_diag}"
        elif lingering_descendant:
            primary_reason = (
                "executor leader exited while descendant process remained alive in process group"
            )
            err_reap = f"{primary_reason}; {cleanup_diag}"
        else:
            err_reap = cleanup_diag
        reap_meta = {"error_kind": "executor_timeout"} if timed_out else {}
        _update_execution_with_retry(settings, execution_id, status=status_reap, error=err_reap, metadata=reap_meta or None)
        db_finalized = True
        reap_evidence: dict[str, Any] = {"kill_sweep": "process-group SIGKILL issued", "writer_dead": False}
        if reap_meta:
            reap_evidence["meta"] = reap_meta
        return ExecutionResult(
            success=False,
            cancelled=cancelled,
            error=reason_or(err_reap),
            started_at=started,
            finished_at=_utc_now(),
            execution_id=execution_id,
            evidence=reap_evidence,
        )

    rc = proc.returncode if proc is not None else None
    full_stdout_text = (stdout_bytes or b"").decode("utf-8", "replace")
    stdout_text = full_stdout_text
    stderr_text = (stderr_bytes or b"").decode("utf-8", "replace")

    sha, fingerprint = "", ""
    if cwd and location == "worktree":
        try:
            identity = target_identity(cwd)
            sha = identity["sha"]
            fingerprint = identity["fingerprint"]
        except SupervisorStateError:
            pass

    parse_failed = False
    parse_error_msg = ""
    if cancelled or timed_out or limit_info["exceeded"] or lingering_descendant or state_read_error is not None:
        result_text, meta = "", {"is_error": True, "subtype": "aborted"}
    else:
        try:
            result_text, meta = parser(full_stdout_text)
            if not isinstance(meta, dict):
                meta = {"is_error": True, "error": "parser returned invalid metadata"}
        except Exception as exc:
            parse_failed = True
            parse_error_msg = f"output parser failed: {exc}"
            result_text, meta = "", {"is_error": True, "subtype": "parser_exception", "error": parse_error_msg}

    meta_error = str(meta.get("error") or "").strip()
    if ctx and getattr(ctx, "metadata", None) and isinstance(ctx.metadata, dict):
        meta.update(ctx.metadata)
    if spawn_digest and "discussion_digest" not in meta:
        meta["discussion_digest"] = spawn_digest

    success = False
    if cancelled:
        status = "cancelled"
        error_text = reason_or(handle.cancel_reason or "cancel requested")
    elif timed_out:
        status = "timeout"
        error_text = reason_or(f"timed out after {timeout_seconds}s; process group killed")
        meta["error_kind"] = "executor_timeout"
    elif limit_info["exceeded"]:
        status = "failed"
        error_text = reason_or(_format_output_limit_error(limit_info, byte_cap))
        meta["error_kind"] = "runtime_error"
    elif state_read_error is not None:
        status = "failed"
        error_text = reason_or(
            f"could not read the task state for over {_TASK_STATE_READ_GRACE_SECONDS:g}s; "
            f"process group killed: {state_read_error}"
        )
        meta["error_kind"] = "runtime_error"
    elif lingering_descendant:
        status = "failed"
        error_text = reason_or(
            "executor leader exited while descendant process remained alive in process group"
        )
        meta["error_kind"] = "runtime_error"
    elif parse_failed:
        status = "failed"
        error_text = reason_or(parse_error_msg)
    else:
        status = "finished" if rc == 0 else "failed"
        success = rc == 0
        if rc == 0:
            error_text = ""
        else:
            stderr_clean = stderr_text.strip()
            stdout_tail = ""
            if not stderr_clean and stdout_text.strip():
                non_json = [ln.strip() for ln in stdout_text.splitlines() if ln.strip() and not ln.strip().startswith("{")]
                if non_json:
                    stdout_tail = " | ".join(non_json[-3:])
            if meta_error and meta_error not in (
                "missing final result envelope",
                "missing unambiguous final pi result",
            ):
                if stderr_clean and meta_error not in stderr_clean:
                    error_text = reason_or(f"{meta_error} | {stderr_clean}")
                else:
                    error_text = reason_or(meta_error)
            else:
                error_text = reason_or(stderr_clean or stdout_tail or meta_error or f"exit code {rc}")

    if success and meta.get("is_error"):
        success = False
        status = "failed"
        error_text = reason_or(meta_error or result_text or stderr_text.strip() or "executor reported error")
    if success and not allow_empty_output and not result_text.strip():
        success = False
        status = "failed"
        error_text = reason_or("executor produced no result text")

    excerpt_base = (result_text or stdout_text or stderr_text)[:byte_cap]
    sanitized_argv = _sanitize_argv_for_evidence(cmd, prompt=prompt)
    record = {
        "execution_id": execution_id,
        "task_id": effective_task_id,
        "role": role.name,
        "executor": executors,
        "model": role.model or "",
        "argv": sanitized_argv,
        "cwd": cwd or "",
        "location": location,
        "return_code": rc if rc is not None else None,
        "status": status,
        "error": error_text,
        "output": excerpt_base,
        "output_bytes": int(stdout_total + stderr_total),
        "sha": sha,
        "fingerprint": fingerprint,
        "meta": meta,
        "started_at": started,
        "finished_at": _utc_now(),
    }
    if spawn_digest:
        record["discussion_digest"] = spawn_digest
    elif ctx and getattr(ctx, "metadata", None) and isinstance(ctx.metadata, dict):
        if "discussion_digest" in ctx.metadata:
            record["discussion_digest"] = ctx.metadata["discussion_digest"]

    try:
        result_path, evidence_path = write_evidence(
            settings, effective_task_id, execution_id, record, excerpt_base
        )
    except OSError as exc:
        success = False
        if status != "cancelled":
            status = "failed"
            error_text = reason_or(f"evidence persistence failed: {exc}")
        with contextlib.suppress(Exception):
            _update_execution_with_retry(
                settings,
                execution_id,
                status=status,
                exit_code=rc,
                error=error_text,
                metadata=meta,
                usage=meta.get("usage"),
            )
        db_finalized = True
        return ExecutionResult(
            success=False,
            output="",
            error=error_text,
            evidence={"return_code": rc, "status": status, "meta": meta},
            started_at=started,
            finished_at=_utc_now(),
            sha=sha,
            fingerprint=fingerprint,
            execution_id=execution_id,
            cancelled=cancelled,
        )

    _update_execution_with_retry(
        settings,
        execution_id,
        status=status,
        exit_code=rc,
        error=error_text,
        result_path=result_path,
        evidence_path=evidence_path,
        metadata=meta,
        usage=meta.get("usage"),
    )
    db_finalized = True

    # Re-check sticky cancellation in case cancel_task arrived right during evidence write.
    ex_after: dict[str, Any] | None = None
    try:
        ex_after = _execution_row(settings, execution_id)
    except sqlite3.Error as exc:
        log.warning(
            "supervisor: failed to re-read execution %s for sticky cancel check: %s",
            execution_id,
            exc,
        )
    if ex_after is not None and ex_after.get("status") == "cancelled":
        cancelled = True
        success = False
        status = "cancelled"
        if not error_text:
            error_text = reason_or(str(ex_after.get("error") or "cancel requested"))

    return ExecutionResult(
        success=success,
        output=truncate(redact_text(result_text), MAX_STORED_OUTPUT_CHARS),
        error=error_text,
        evidence={
            "return_code": rc,
            "status": status,
            "evidence_path": evidence_path,
            "result_path": result_path,
            "stdout_excerpt": truncate(redact_text(stdout_text), 4000),
            "stderr_excerpt": truncate(redact_text(stderr_text), 4000),
            "meta": meta,
        },
        started_at=started,
        finished_at=_utc_now(),
        sha=sha,
        fingerprint=fingerprint,
        execution_id=execution_id,
        cancelled=cancelled,
    )
