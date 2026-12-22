"""SSE streaming handlers for the Web Console."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from http import HTTPStatus
from typing import Any

from channel.types import InboundMessage

logger = logging.getLogger("conveyor.web")

# How long one job stream stays open. When it passes, the connection closes
# so the browser sees EOF and reconnects from the last sequence.
STREAM_EVENTS_DEADLINE_SECONDS = 900


def stream_events(handler: Any, query: dict[str, list[str]]) -> None:
    job_id = str((query.get("job_id") or [""])[0])
    if not job_id or handler.server.control.get_job(job_id) is None:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "job not found"})
        return
    try:
        sequence = max(0, int((query.get("after") or ["0"])[0]))
    except ValueError:
        sequence = 0
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    handler.close_connection = True
    last_heartbeat = 0.0
    deadline = time.monotonic() + STREAM_EVENTS_DEADLINE_SECONDS
    try:
        while time.monotonic() < deadline:
            events = handler.server.control.events(job_id, sequence, 200)
            for event in events:
                sequence = max(sequence, int(event["sequence"]))
                data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                handler.wfile.write(f"id: {event['event_id']}\nevent: agent\ndata: {data}\n\n".encode("utf-8"))
            now = time.monotonic()
            if events or now - last_heartbeat >= 15:
                if not events:
                    handler.wfile.write(b": heartbeat\n\n")
                handler.wfile.flush()
                last_heartbeat = now
            time.sleep(0.75)
    except (BrokenPipeError, ConnectionResetError):
        return
    except Exception:
        # Headers are already out; a JSON 500 would land inside the event stream.
        logger.exception("Event stream failed")
        return


def stream_chat(
    handler: Any,
    msg: InboundMessage,
    settings: Any,
    durable_session_id: str,
    prompt: str,
    *,
    heard: str | None = None,
) -> None:
    import queue
    from conveyor.web.web_chat import WebChatPort, run_web_chat

    event_queue: queue.Queue = queue.Queue()
    port = WebChatPort(event_queue, settings, durable_session_id, prompt=prompt)

    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    handler.close_connection = True

    future = None
    try:
        # Emit session event first
        session_data = json.dumps({"session_id": durable_session_id}, ensure_ascii=False)
        handler.wfile.write(f"event: session\ndata: {session_data}\n\n".encode("utf-8"))
        handler.wfile.flush()
        if heard is not None:
            # ``transcript`` is the recognized text alone, for clients that
            # show it without the prefix.
            heard_data = json.dumps({"text": f"🎤 听到：{heard}", "transcript": heard}, ensure_ascii=False)
            handler.wfile.write(f"event: heard\ndata: {heard_data}\n\n".encode("utf-8"))
            handler.wfile.flush()

        runner = getattr(handler.server.control, "runner", None)
        future = asyncio.run_coroutine_threadsafe(
            run_web_chat(msg, port, settings, runner, prompt),
            handler.server.loop,
        )

        from handlers.intent import computer_chat_budget_seconds
        budget = computer_chat_budget_seconds(settings, prompt)
        deadline = time.monotonic() + (budget if budget is not None else 180.0)
        done = False
        while not done:
            now = time.monotonic()
            if now > deadline:
                future.cancel()
                if getattr(port, "job_id", ""):
                    # The agent job keeps running and its answer is saved
                    # to this conversation when it ends. A retryable error
                    # here made the owner resend and start a duplicate job.
                    note = json.dumps({"text": (
                        "任务还在后台执行，完成后结果会出现在这段对话里（刷新即可看到），不用重发。"
                    )}, ensure_ascii=False)
                    done_data = json.dumps({"outcome": "background"}, ensure_ascii=False)
                    handler.wfile.write(f"event: message\ndata: {note}\n\nevent: done\ndata: {done_data}\n\n".encode("utf-8"))
                    handler.wfile.flush()
                    break
                err_data = json.dumps({"error": "Request timed out"}, ensure_ascii=False)
                done_data = json.dumps({"outcome": "timeout"}, ensure_ascii=False)
                handler.wfile.write(f"event: error\ndata: {err_data}\n\nevent: done\ndata: {done_data}\n\n".encode("utf-8"))
                handler.wfile.flush()
                break

            try:
                event_name, data = event_queue.get(timeout=0.25)
            except queue.Empty:
                if future.done():
                    exc = future.exception()
                    if exc is not None:
                        logger.error("Chat coroutine failed", exc_info=exc)
                        err_data = json.dumps({"error": "Internal error"}, ensure_ascii=False)
                        done_data = json.dumps({"outcome": "error"}, ensure_ascii=False)
                        handler.wfile.write(f"event: error\ndata: {err_data}\n\nevent: done\ndata: {done_data}\n\n".encode("utf-8"))
                        handler.wfile.flush()
                    break
                continue

            payload = json.dumps(data, ensure_ascii=False)
            handler.wfile.write(f"event: {event_name}\ndata: {payload}\n\n".encode("utf-8"))
            handler.wfile.flush()
            if event_name == "done":
                done = True
                handler.close_connection = True
    except (BrokenPipeError, ConnectionResetError):
        if future is not None:
            future.cancel()
        logger.debug("Chat client disconnected: %s", handler.client_address[0])
    except Exception:
        # Headers are already out; a JSON 500 would land inside the event stream.
        if future is not None:
            future.cancel()
        logger.exception("Chat stream failed")
