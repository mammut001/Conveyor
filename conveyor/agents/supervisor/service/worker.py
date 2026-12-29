from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable

from conveyor.agents import agent_supervisor as ags
from conveyor.core.redaction import redact_text, truncate

from . import projects
from .common import (
    is_enabled,
)
from .git_paths import (
    _canonical_internal_path,
)

log = logging.getLogger("conveyor.supervisor_service")

# ---------------------------------------------------------------------------
# Owned Asyncio Worker Manager on WebConsoleServer's loop
# ---------------------------------------------------------------------------

def _remove_stale_project_markers(settings: Any) -> None:
    """Files an interrupted project creation left behind. A failure never stops recovery."""
    try:
        removed = projects.clear_stale_project_create_markers(settings)
        if removed > 0:
            log.info("removed %d stale project-create marker(s)", removed)
    except Exception:
        log.debug("stale project marker cleanup failed", exc_info=True)


class SupervisorWorkerManager:
    """Owns at most one durable queue consumer on a `WebConsoleServer`'s event loop.

    - Runs `ags.recover_on_startup(settings)` once when starting on the server's
      loop so stale orphaned processes/tasks from prior runs are reconciled
      without falsely interrupting in-flight flows on subsequent poll ticks.
    - Claims queued tasks via `ags.claim_task(settings)` and runs
      `ags.run_supervisor_flow(settings, task_id)` up to `ags.MAX_CONCURRENT_FLOWS`.
    - Advances the goal-driven loop (`supervisor_goals.advance_goals`) once per tick,
      after claiming available tasks, as a single-flight background task so a slow
      evaluator chat call never blocks task claiming.
    - Supports immediate wakeup on `POST /api/supervisor/tasks/:id/dispatch` and
      clean cancellation/shutdown when `WebConsoleServer.server_close()` runs.
    - Registers a goal-loop wake hook on start, so a goal answered from a phone
      (`/goal_reply` in the bot process, which owns no server) wakes this loop too.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self._lock = threading.Lock()
        self._settings: Any = None
        self._server: Any = None
        self._worker_task: asyncio.Task[None] | None = None
        self._wake_event: asyncio.Event | None = None
        self._active_flows: dict[str, asyncio.Task[Any]] = {}
        self._goals_task: asyncio.Task[None] | None = None
        self._recovered_once = False
        self._closed = False
        self._wake_unregister: Callable[[], None] | None = None

    def wake(self, settings: Any = None) -> None:
        """Wake the worker loop from ANY thread (e.g. a Telegram goal reply)."""
        self.ensure_started(self._settings if settings is None else settings, wake=True)

    def _register_goal_wake_hook(self) -> None:
        """Let `supervisor_goals.reply_goal` / `stop_goal` wake this loop without a
        server handle: a `/goal_reply` answered on a phone runs in the bot process,
        which never sees the `WebConsoleServer` that owns this manager."""
        with self._lock:
            if self._closed or self._wake_unregister is not None:
                return
        from conveyor.agents.supervisor_goals import set_goal_wake_hook

        unregister = set_goal_wake_hook(self.wake)
        with self._lock:
            if self._closed:
                if unregister is not None:
                    unregister()
                return
            self._wake_unregister = unregister

    def _unregister_goal_wake_hook(self) -> None:
        with self._lock:
            unregister = self._wake_unregister
            self._wake_unregister = None
        if unregister is not None:
            unregister()

    def ensure_started(self, settings: Any, *, wake: bool = False, server: Any = None) -> None:
        if not is_enabled(settings):
            return
        self._register_goal_wake_hook()
        with self._lock:
            if self._closed:
                return
            self._settings = settings
            if server is not None:
                self._server = server
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is self.loop:
            self._start_on_loop(wake=wake)
        elif self.loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._async_ensure(wake=wake), self.loop)
            try:
                fut.result(timeout=5.0)
            except Exception:
                log.warning("supervisor worker wakeup timed out", exc_info=True)

    async def _async_ensure(self, *, wake: bool) -> None:
        self._start_on_loop(wake=wake)

    def _start_on_loop(self, *, wake: bool) -> None:
        with self._lock:
            if self._closed or self._settings is None or not is_enabled(self._settings):
                return
            if self._wake_event is None:
                self._wake_event = asyncio.Event()
            if self._worker_task is None or self._worker_task.done():
                self._worker_task = self.loop.create_task(
                    self._run_loop(),
                    name="conveyor-web-supervisor-worker",
                )
            if wake and self._wake_event is not None:
                self._wake_event.set()

    async def _run_loop(self) -> None:
        if not self._recovered_once:
            self._recovered_once = True
            try:
                if self._settings is not None and is_enabled(self._settings):
                    _remove_stale_project_markers(self._settings)
                    ags.recover_on_startup(self._settings)
                    from conveyor.agents.supervisor_goals import recover_on_startup as recover_goals_on_startup

                    recover_goals_on_startup(self._server, self._settings)
            except Exception:
                log.exception("supervisor startup recovery failed")

        while not self._closed:
            settings = self._settings
            if settings is not None and is_enabled(settings):
                try:
                    await self._claim_available(settings)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("supervisor worker claim cycle failed")

                # Goal-driven loop: one single-flight background pass per tick. Never
                # awaited inline — an evaluator chat call can take minutes, and blocking
                # here would stall task claiming for the whole server.
                self._start_goals_pass(settings)

            if self._wake_event is None:
                self._wake_event = asyncio.Event()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=0.5)
                self._wake_event.clear()
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break

    def _start_goals_pass(self, settings: Any) -> None:
        """Start `advance_goals` in the background unless the previous pass is still
        running (single-flight). Called from the worker loop only."""
        if self._closed:
            return
        with self._lock:
            goals_task = self._goals_task
            if goals_task is not None and not goals_task.done():
                return
        try:
            from conveyor.agents.supervisor_goals import advance_goals

            task = self.loop.create_task(
                advance_goals(self._server, settings),
                name="conveyor-supervisor-goals",
            )
        except Exception:
            log.exception("supervisor goal pass could not be started")
            return
        with self._lock:
            self._goals_task = task
        task.add_done_callback(self._on_goals_pass_done)

    def _on_goals_pass_done(self, task: "asyncio.Future[Any]") -> None:
        with self._lock:
            if self._goals_task is task:
                self._goals_task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("supervisor goal advance cycle failed: %s", redact_text(f"{type(exc).__name__}: {exc}"))

    def _on_flow_done(self, settings: Any, task_id: str, flow_task: asyncio.Future[Any]) -> None:
        # Remove entry ONLY if map still points to this done future
        # (avoid old callback popping new retry flow with same id).
        if self._active_flows.get(task_id) is flow_task:
            self._active_flows.pop(task_id, None)

        is_cancelled = False
        flow_exc: BaseException | None = None
        if not flow_task.done():
            pass
        elif flow_task.cancelled():
            is_cancelled = True
        else:
            try:
                flow_exc = flow_task.exception()
            except (asyncio.CancelledError, asyncio.InvalidStateError):
                is_cancelled = flow_task.cancelled()
            except Exception as e:
                flow_exc = e

        if flow_task.done() and not is_cancelled and flow_exc is None:
            try:
                flow_task.result()
            except (asyncio.CancelledError, asyncio.InvalidStateError):
                is_cancelled = flow_task.cancelled()
            except Exception as e:
                flow_exc = e

        terminal_states = getattr(ags, "TERMINAL_STATES", ("completed", "failed", "cancelled", "interrupted"))

        if flow_exc is not None:
            clean_err = redact_text(f"{type(flow_exc).__name__}: {flow_exc}").strip() or "supervisor flow error"
            log.error("supervisor flow %s raised unexpected exception: %s", task_id, clean_err)
            try:
                task = ags.get_task(settings, task_id)
            except Exception as db_err:
                log.error(
                    "Failed to query task %s after flow exception; DB error: %s",
                    task_id,
                    redact_text(str(db_err)),
                )
                return

            if task is not None:
                cur_state = str(task.get("state") or "")
                # Terminalizes unexpected errors if task still nonterminal and DB available;
                # preserves cancelled/completed states.
                if cur_state not in terminal_states:
                    try:
                        ags.transition(
                            settings,
                            task_id,
                            "failed",
                            stage="unexpected_error",
                            error=clean_err,
                        )
                    except Exception as trans_err:
                        log.error(
                            "Failed to transition task %s to failed: %s",
                            task_id,
                            redact_text(str(trans_err)),
                        )
                        return

        # Releases worktree lock ONLY when ags.lock_release_safe proves writer dead.
        # Never clear uncertain startup/process fences.
        # If DB error, log honest failure/preserve fence rather than phantom completed.
        try:
            cur_task = ags.get_task(settings, task_id)
            if cur_task is not None and str(cur_task.get("state") or "") in terminal_states:
                wp = _canonical_internal_path(str(cur_task.get("worktree_path") or ""))
                if wp and ags.lock_release_safe(settings, wp, task_id):
                    ags.release_worktree_lock(settings, wp, task_id)
        except Exception as lock_err:
            log.error(
                "Failed to check/release worktree lock for task %s: %s",
                task_id,
                redact_text(str(lock_err)),
            )

    async def _claim_available(self, settings: Any) -> None:
        if self._closed:
            return
        for tid, flow in list(self._active_flows.items()):
            if flow.done():
                self._on_flow_done(settings, tid, flow)

        max_flows = max(1, int(getattr(ags, "MAX_CONCURRENT_FLOWS", 2)))
        while not self._closed and len(self._active_flows) < max_flows:
            claimed = ags.claim_task(settings)
            if claimed is None:
                break
            tid = str(claimed["id"])
            flow_task = self.loop.create_task(
                ags.run_supervisor_flow(settings, tid),
                name=f"conveyor-supervisor-flow-{tid[:16]}",
            )
            self._active_flows[tid] = flow_task
            flow_task.add_done_callback(
                lambda _f, task_key=tid, s=settings: self._on_flow_done(s, task_key, _f)
            )

    def cancel_flow(self, settings: Any, task_id: str, *, reason: str) -> None:
        # Cancel ONLY verified exact task-owned executions via ags.cancel_task/cancel_execution.
        # Legacy unknown rows (task_id='') must NOT be killed or reassigned by timestamp.
        for ex in ags.list_executions(settings, task_id=task_id, limit=50):
            if ex.get("status") in ("spawning", "running") and str(ex.get("task_id") or "").strip() == task_id:
                try:
                    ags.cancel_execution(settings, str(ex["execution_id"]), reason=reason)
                except Exception:
                    pass

        ags.cancel_task(settings, task_id, reason=reason)

        flow_task = self._active_flows.get(task_id)
        if flow_task is not None and not flow_task.done() and self.loop.is_running():
            async def _cancel_and_wait() -> None:
                if not flow_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(flow_task), timeout=0.8)
                        return
                    except asyncio.TimeoutError:
                        flow_task.cancel()
                    except Exception:
                        return
                try:
                    await asyncio.wait_for(flow_task, timeout=3.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    pass

            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if running_loop is not self.loop:
                fut = asyncio.run_coroutine_threadsafe(_cancel_and_wait(), self.loop)
                try:
                    fut.result(timeout=4.0)
                except Exception:
                    pass
            else:
                if not flow_task.done():
                    flow_task.cancel()

        task_after = ags.get_task(settings, task_id) or {}
        wp = _canonical_internal_path(str(task_after.get("worktree_path") or ""))
        if wp and ags.lock_release_safe(settings, wp, task_id):
            ags.release_worktree_lock(settings, wp, task_id)

    def stop(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._unregister_goal_wake_hook()

        async def _shutdown() -> None:
            # Stop the poll loop first so it cannot launch new flows or goal passes
            # before we snapshot and cancel active tasks.
            with self._lock:
                worker = self._worker_task
            if worker is not None and not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

            with self._lock:
                flows = list(self._active_flows.values())
                goals_task = self._goals_task
            for f in flows:
                if not f.done():
                    f.cancel()
            if goals_task is not None and not goals_task.done():
                goals_task.cancel()
            pending = [
                t
                for t in flows + ([goals_task] if goals_task else [])
                if t is not None and not t.done()
            ]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        if self.loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is self.loop:
            self.loop.create_task(_shutdown())
        elif self.loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(_shutdown(), self.loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass


SupervisorWorker = SupervisorWorkerManager


_SERVER_MANAGER_LOCK = threading.Lock()


def _worker_manager_for_server(server: Any) -> SupervisorWorkerManager | None:
    if server is None or getattr(server, "loop", None) is None:
        return None
    with _SERVER_MANAGER_LOCK:
        mgr = getattr(server, "_supervisor_worker_manager", None)
        if mgr is None:
            mgr = SupervisorWorkerManager(server.loop)
            setattr(server, "_supervisor_worker_manager", mgr)
        return mgr


def ensure_server_worker(server: Any, settings: Any, *, wake: bool = False) -> SupervisorWorkerManager | None:
    if not is_enabled(settings):
        return None
    mgr = _worker_manager_for_server(server)
    if mgr is not None:
        mgr.ensure_started(settings, wake=wake, server=server)
    return mgr


def stop_server_worker(server: Any) -> None:
    if server is None:
        return
    with _SERVER_MANAGER_LOCK:
        mgr = getattr(server, "_supervisor_worker_manager", None)
    if mgr is not None:
        mgr.stop()
