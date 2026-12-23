from __future__ import annotations

import asyncio
import contextlib
import os
from typing import Any, Callable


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
