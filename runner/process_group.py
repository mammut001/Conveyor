"""Stop a CLI child together with the processes it started.

Children must be spawned with start_new_session=True, so the group id is the
leader's pid. Only pass processes this process started itself.
"""
from __future__ import annotations

import asyncio
import os
import signal
from typing import Any, Iterable


def _shares_our_group(pid: int) -> bool:
    try:
        return os.getpgid(pid) == os.getpgrp()
    except ProcessLookupError:
        # Already reaped: with start_new_session its group id is still its pid.
        return False


def signal_group(process: Any, sig: int) -> None:
    """Send sig to the child's process group, or to the child alone if the
    group is ours or the process has no real pid."""
    pid = process.pid
    try:
        if isinstance(pid, int) and pid > 1 and not _shares_our_group(pid):
            os.killpg(pid, sig)
        else:
            process.send_signal(sig)
    except (ProcessLookupError, PermissionError):
        pass


async def wait_leader(process: Any) -> int | None:
    """Return the leader's exit code once it exits. Process.wait() also waits
    for the pipes, which a background child can hold open for ever."""
    while process.returncode is None:
        await asyncio.sleep(0.02)
    return process.returncode


async def stop_group(process: Any, grace: float = 5.0) -> int | None:
    """SIGTERM the leader, wait up to grace seconds, then SIGKILL the group."""
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(wait_leader(process), grace)
        except asyncio.TimeoutError:
            pass
    signal_group(process, signal.SIGKILL)
    return await wait_leader(process)


async def cancel_after_spawn(job: Any, process: Any, stop: Any = stop_group) -> bool:
    """Stop a freshly spawned child when a cancel arrived before job.process was set."""
    if not job.cancel_requested:
        return False
    if process.stdin is not None:
        process.stdin.close()
    try:
        job.return_code = await stop(process)
    finally:
        signal_group(process, signal.SIGKILL)
        job.process = None
    job.error = "cancelled"
    return True


async def drain_readers(tasks: Iterable[asyncio.Task], timeout: float = 5.0) -> list[Any]:
    """Give the reader tasks timeout seconds to reach EOF, cancel the rest,
    and return their results in order."""
    tasks = list(tasks)
    if not tasks:
        return []
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        task.cancel()
    return await asyncio.gather(*tasks, return_exceptions=True)
