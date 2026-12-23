from __future__ import annotations

import asyncio
from typing import Any, Callable


async def run_blocking(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run a synchronous step in a worker thread.

    If the caller task is cancelled while the thread step is in flight, wait for
    it to finish before propagating ``CancelledError`` so callers never proceed
    or release locks while SQLite writes or git calls are still active.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        while not fut.done():
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                pass
            except BaseException:
                break
        raise
