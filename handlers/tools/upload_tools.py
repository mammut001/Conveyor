"""handlers/tools/upload_tools.py — desktop thumbnail upload tools."""
from __future__ import annotations

import time

from channel.types import InboundMessage
from conveyor.core.config import Settings
from handlers.ops import _safe_truncate

def upload_temp_dir_configuration_error(settings: Settings) -> str | None:
    raw = (settings.conveyor_desktop_upload_temp_dir or "").strip()
    if not raw:
        return None
    import os
    from pathlib import Path
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        return "CONVEYOR_DESKTOP_UPLOAD_TEMP_DIR must be an absolute path."
    return None


def resolve_upload_temp_dir(settings: Settings) -> Path:
    import os
    from pathlib import Path
    raw = (settings.conveyor_desktop_upload_temp_dir or "").strip()
    if raw:
        path = Path(os.path.expanduser(raw))
        if path.is_absolute():
            return path
    return settings.codex_memory_root / "desktop" / "uploads"


def _format_upload_summary(record: dict) -> list[str]:
    lines = [
        f"- {record.get('upload_id', '?')}: {record.get('status', '?')}",
    ]
    if record.get("created_at"):
        lines.append(f"  created: {record['created_at']}")
    if record.get("observe_request_id"):
        lines.append(f"  observe_id: {record['observe_request_id']}")
    result = record.get("result")
    if isinstance(result, dict) and record.get("status") == "completed":
        lines.append(f"  size: {result.get('width', '?')}x{result.get('height', '?')}")
        lines.append(f"  bytes: {result.get('bytes', '?')}")
        if record.get("delivered"):
            lines.append("  status: delivered to chat")
        elif record.get("delivery_error"):
            lines.append("  status: delivery failed")
            lines.append(f"  error: {record['delivery_error']}")
            if record.get("delivery_failed_at"):
                lines.append(f"  failed_at: {record['delivery_failed_at']}")
        elif record.get("delivery_failed"):
            lines.append("  status: delivery failed")
        else:
            lines.append("  status: pending delivery")
    error = record.get("error")
    if error and record.get("status") == "failed":
        lines.append(f"  error: {error}")
    return lines


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime, timezone
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def exec_desktop_upload_request(
    settings: Settings,
    msg: InboundMessage,
    arg: str,
) -> str:
    from conveyor.desktop.desktop_observe_requests import load_observe_requests
    from conveyor.desktop.desktop_upload_requests import create_upload_request

    temp_dir_err = upload_temp_dir_configuration_error(settings)
    if temp_dir_err:
        return _safe_truncate(f"Desktop upload request failed\n\nReason: invalid_upload_temp_dir\n{temp_dir_err}")

    observe_store = load_observe_requests(settings)
    observe_record = None

    arg = (arg or "").strip()
    if not arg:
        latest_completed = None
        latest_time = None
        for record in observe_store.values():
            if record.get("status") == "completed":
                created = _parse_iso(record.get("created_at"))
                if created is not None:
                    if latest_time is None or created > latest_time:
                        latest_time = created
                        latest_completed = record
        if latest_completed:
            observe_record = latest_completed
        else:
            return _safe_truncate("错误: 找不到任何已完成的 observe 截图请求。")
    elif arg.startswith("obs_"):
        observe_record = observe_store.get(arg)
    else:
        for record in observe_store.values():
            result = record.get("result")
            if isinstance(result, dict) and result.get("screenshot_id") == arg:
                observe_record = record
                break

    if not observe_record:
        return _safe_truncate(f"错误: 找不到对应的 observe 请求或截图 ID: {arg}")

    if observe_record.get("status") != "completed":
        return _safe_truncate(f"错误: observe 请求状态为 {observe_record.get('status')}，必须为 completed 才能申请上传预览。")

    result = create_upload_request(settings, observe_record, msg)
    if not result.get("ok"):
        error = result.get("error", "upload_unavailable")
        message = result.get("message") or "Remote upload is unavailable."
        lines = [
            "Desktop upload request failed",
            "",
            f"Reason: {error}",
            message,
            "",
            "Checks:",
            "- Desktop upload enabled",
            "- Source observe completed",
            "- Pending upload count below limit",
        ]
        return _safe_truncate("\n".join(lines))

    record = result.get("request") or {}
    ttl_minutes = max(1, settings.conveyor_desktop_upload_ttl_seconds // 60)
    lines = [
        "🖼️ Thumbnail upload requested",
        "",
        f"Upload: {record.get('upload_id', '?')}",
        f"Source observe request: {record.get('observe_request_id', '?')}",
        "Mode: thumbnail only",
        f"Limit: {record.get('max_width')}x{record.get('max_height')}, {record.get('max_bytes') // 1000} KB",
        f"Expires: {ttl_minutes} minutes",
        "",
        "The Mac agent will generate a small preview and send it to this chat.",
        "No full-resolution screenshot will be uploaded.",
        "Computer Use control is not implemented.",
    ]
    return _safe_truncate("\n".join(lines))


async def exec_desktop_upload_status(
    settings: Settings,
    arg: str,
    *,
    port: Any = None,
    msg: Any = None,
) -> str:
    import logging
    from pathlib import Path
    from conveyor.desktop.desktop_upload_requests import (
        load_upload_requests,
        list_recent_upload_requests,
        mark_upload_delivered,
        mark_upload_delivery_failed,
    )
    from nodes.registry import list_nodes
    from nodes.types import NodeStatus, NodeType

    logger = logging.getLogger("conveyor.observe_tools")
    temp_dir_err = upload_temp_dir_configuration_error(settings)

    if temp_dir_err is None and port is not None and msg is not None:
        store = load_upload_requests(settings)
        for upload_id, record in store.items():
            if record.get("status") == "completed" and not record.get("delivered") and not record.get("delivery_error"):
                # Another channel's upload is listed below, not sent through this port.
                if (
                    record.get("created_by_channel") != getattr(msg, "channel", None)
                    or record.get("created_by_chat_id") != getattr(msg, "chat_id", None)
                ):
                    continue
                result = record.get("result")
                if not isinstance(result, dict) or not result.get("thumbnail_path"):
                    continue
                thumbnail_path = result.get("thumbnail_path")
                if not Path(thumbnail_path).exists():
                    logger.warning(
                        "upload_status: thumbnail_missing upload_id=%s path=%s",
                        upload_id,
                        thumbnail_path,
                    )
                    mark_upload_delivery_failed(
                        settings,
                        upload_id,
                        "thumbnail_missing",
                        message="Thumbnail temp file not found on VPS.",
                    )
                    continue
                if not hasattr(port, "send_image"):
                    continue
                caption = f"Thumbnail for observe {record.get('observe_request_id')}"
                target_chat_id = record.get("created_by_chat_id") or msg.chat_id
                target_channel = record.get("created_by_channel") or msg.channel
                logger.debug(
                    "upload_status: sending upload_id=%s to channel=%s chat_id=%s...",
                    upload_id,
                    target_channel,
                    (target_chat_id or "")[:8],
                )
                try:
                    await port.send_image(
                        chat_id=target_chat_id,
                        image_path=thumbnail_path,
                        caption=caption,
                    )
                    mark_upload_delivered(
                        settings,
                        upload_id,
                        channel=target_channel,
                        chat_id=target_chat_id,
                    )
                    logger.info(
                        "upload_status: delivered upload_id=%s to channel=%s",
                        upload_id,
                        target_channel,
                    )
                except Exception as exc:
                    error_name = type(exc).__name__
                    error_msg = str(exc)[:200]
                    logger.exception(
                        "upload_status: delivery failed upload_id=%s error=%s",
                        upload_id,
                        error_name,
                    )
                    mark_upload_delivery_failed(
                        settings,
                        upload_id,
                        error_name,
                        message=error_msg,
                    )

    lines = [
        "Desktop Upload Status (P5.4)",
        "",
        "This command shows status and triggers pending thumbnail deliveries.",
        "Mac agent must run: python desktop_agent.py --poll-observe",
        "",
    ]
    if temp_dir_err:
        lines.append(f"Configuration Error: {temp_dir_err}")
        lines.append("")

    desktop_nodes = [n for n in list_nodes(settings) if n.node_type == NodeType.DESKTOP]
    if desktop_nodes:
        node = desktop_nodes[0]
        state = "online" if node.status == NodeStatus.ONLINE else "offline"
        lines.append(f"Desktop agent: {state} ({node.node_id})")
        if node.status == NodeStatus.ONLINE and node.last_seen_at is not None:
            lines.append(f"Last seen: {max(0, int(time.time() - node.last_seen_at))}s ago")
    else:
        lines.append("Desktop node: not enabled")
    lines.append("")

    recent = list_recent_upload_requests(settings, limit=5)
    if recent:
        lines.append("Recent upload requests:")
        for record in recent:
            lines.extend(_format_upload_summary(record))
        lines.append("")
    else:
        lines.append("Recent upload requests: (none)")
        lines.append("")

    return _safe_truncate("\n".join(lines))


async def exec_desktop_upload_cancel(settings: Settings, arg: str) -> str:
    from conveyor.desktop.desktop_upload_requests import cancel_upload_request
    upload_id = (arg or "").strip()
    if not upload_id:
        return "用法: /upload_cancel <upload_id>"
    result = cancel_upload_request(settings, upload_id)
    if not result.get("ok"):
        return _safe_truncate(
            f"Cancel failed: {result.get('error', 'unknown')} "
            f"(status={result.get('status', '?')})"
        )
    record = result.get("request") or {}
    return _safe_truncate(
        f"Upload request cancelled: {record.get('upload_id', upload_id)}"
    )


async def exec_desktop_upload_resend(
    settings: Settings,
    arg: str,
    *,
    port: Any = None,
    msg: Any = None,
) -> str:
    """Resend a completed upload thumbnail to chat (P5.4.2).

    Resets delivery tracking fields, then re-attempts send_image.
    Accepts an upload_id argument. Without argument, looks for the
    most recent completed-but-undelivered or delivery-failed request.
    """
    import logging
    from pathlib import Path
    from conveyor.desktop.desktop_upload_requests import (
        get_upload_request,
        list_recent_upload_requests,
        mark_upload_delivered,
        mark_upload_delivery_failed,
        reset_upload_delivery,
    )

    logger = logging.getLogger("conveyor.observe_tools")
    upload_id = (arg or "").strip()

    # Find the target record
    record = None
    if upload_id:
        record = get_upload_request(settings, upload_id)
        if not record:
            return _safe_truncate(f"Upload request not found: {upload_id}")
    else:
        # Use most recent completed request
        for r in list_recent_upload_requests(settings, limit=10):
            if r.get("status") == "completed":
                record = r
                upload_id = r.get("upload_id", "")
                break
        if not record:
            return _safe_truncate("No completed upload request found to resend.")

    if record.get("status") != "completed":
        return _safe_truncate(
            f"Upload {upload_id} is not completed (status={record.get('status')}). "
            "Only completed uploads can be resent."
        )

    result = record.get("result")
    if not isinstance(result, dict) or not result.get("thumbnail_path"):
        return _safe_truncate(
            f"Upload {upload_id}: no thumbnail path in completed result."
        )

    thumbnail_path = result["thumbnail_path"]
    if not Path(thumbnail_path).exists():
        return _safe_truncate(
            f"Upload {upload_id}: thumbnail file missing (already cleaned up?). "
            "Create a new upload request."
        )

    if port is None or not hasattr(port, "send_image"):
        return _safe_truncate(
            "Cannot resend: no outbound port with send_image available."
        )

    # Reset delivery tracking before resend
    reset_result = reset_upload_delivery(settings, upload_id)
    if not reset_result.get("ok"):
        return _safe_truncate(
            f"Reset failed: {reset_result.get('error', 'unknown')}"
        )

    if msg is None:
        return _safe_truncate("Cannot resend: no inbound message context.")

    caption = f"Thumbnail for observe {record.get('observe_request_id')}"
    target_chat_id = record.get("created_by_chat_id") or msg.chat_id
    target_channel = record.get("created_by_channel") or msg.channel
    logger.debug(
        "upload_resend: sending upload_id=%s to channel=%s chat_id=%s...",
        upload_id,
        target_channel,
        (target_chat_id or "")[:8],
    )
    try:
        await port.send_image(
            chat_id=target_chat_id,
            image_path=thumbnail_path,
            caption=caption,
        )
        mark_upload_delivered(
            settings,
            upload_id,
            channel=target_channel,
            chat_id=target_chat_id,
        )
        logger.info("upload_resend: delivered upload_id=%s", upload_id)
        return _safe_truncate(
            f"✅ Thumbnail resent and marked delivered.\n"
            f"Upload: {upload_id}\n"
            f"Channel: {target_channel}\n"
            f"Run /upload_status to confirm."
        )
    except Exception as exc:
        error_name = type(exc).__name__
        error_msg = str(exc)[:200]
        logger.exception("upload_resend: delivery failed upload_id=%s", upload_id)
        mark_upload_delivery_failed(
            settings,
            upload_id,
            error_name,
            message=error_msg,
        )
        return _safe_truncate(
            f"❌ Resend failed for upload {upload_id}.\n"
            f"Error: {error_name}\n"
            f"Run /upload_status for details."
        )


async def exec_desktop_upload_cleanup(settings: Settings, _arg: str) -> str:
    temp_dir_err = upload_temp_dir_configuration_error(settings)
    if temp_dir_err:
        return f"Refusing cleanup: {temp_dir_err}"

    upload_dir = resolve_upload_temp_dir(settings)
    if not upload_dir.exists():
        return "No upload temp directory exists."

    upload_dir = upload_dir.resolve()
    retention = settings.conveyor_desktop_upload_retention_seconds
    now = time.time()
    deleted_count = 0
    total_size = 0

    for p in upload_dir.iterdir():
        if p.is_symlink():
            continue
        if p.is_file():
            # Check directory traversal safety
            try:
                p.resolve().relative_to(upload_dir)
            except ValueError:
                continue

            mtime = p.stat().st_mtime
            if now - mtime > retention:
                total_size += p.stat().st_size
                try:
                    p.unlink()
                    deleted_count += 1
                except Exception:
                    pass
    return f"Cleanup completed. Deleted {deleted_count} file(s) ({total_size} bytes)."


async def deliver_completed_uploads(
    settings: Settings,
    *,
    port: Any,
    msg: Any,
    only_chat_id: str | None = None,
    only_upload_id: str | None = None,
    limit: int = 3,
) -> list[dict]:
    """Deliver undelivered completed thumbnail uploads to their original chat.

    - Only sends to created_by_chat_id (scoped by only_chat_id if provided).
    - Calls send_image then mark only on success; on fail marks delivery_failed.
    - Does not hold upload lock across network I/O.
    - Reuses P5.4.2 delivery correctness (no false delivered, safe paths).
    - Never sends full paths or to wrong chat.
    """
    import logging
    from pathlib import Path
    from conveyor.desktop.desktop_upload_requests import (
        load_upload_requests,
        mark_upload_delivered,
        mark_upload_delivery_failed,
    )

    logger = logging.getLogger("conveyor.observe_tools")
    if port is None or not hasattr(port, "send_image"):
        return []

    store = load_upload_requests(settings)
    candidates: list[tuple[str, dict, str]] = []
    for upload_id, record in list(store.items()):
        if not isinstance(record, dict):
            continue
        if record.get("status") != "completed":
            continue
        if record.get("delivered") or record.get("delivery_failed"):
            continue
        if only_chat_id and record.get("created_by_chat_id") != only_chat_id:
            continue
        if only_upload_id and upload_id != only_upload_id:
            continue
        result = record.get("result")
        if not isinstance(result, dict) or not result.get("thumbnail_path"):
            continue
        thumb_path = result["thumbnail_path"]
        candidates.append((upload_id, record, thumb_path))
        if len(candidates) >= limit:
            break

    delivered: list[dict] = []
    for upload_id, record, thumb_path in candidates:
        p = Path(thumb_path)
        if not p.exists():
            mark_upload_delivery_failed(
                settings,
                upload_id,
                "thumbnail_missing",
                message="Thumbnail temp file not found on VPS.",
            )
            continue
        caption = f"Thumbnail for observe {record.get('observe_request_id')}"
        target_chat_id = record.get("created_by_chat_id") or (getattr(msg, "chat_id", None) if msg else None)
        target_channel = record.get("created_by_channel") or (getattr(msg, "channel", None) if msg else None)
        if not target_chat_id:
            continue
        logger.debug(
            "deliver_completed_uploads: sending upload_id=%s to channel=%s chat=%s",
            upload_id,
            target_channel,
            (target_chat_id or "")[:8],
        )
        try:
            await port.send_image(
                chat_id=target_chat_id,
                image_path=str(thumb_path),
                caption=caption,
            )
            mark_upload_delivered(
                settings,
                upload_id,
                channel=target_channel,
                chat_id=target_chat_id,
            )
            delivered.append(dict(record))
            logger.info("deliver_completed_uploads: delivered upload_id=%s", upload_id)
        except Exception as exc:
            error_name = type(exc).__name__
            error_msg = str(exc)[:200]
            logger.exception("deliver_completed_uploads: delivery failed upload_id=%s", upload_id)
            mark_upload_delivery_failed(
                settings,
                upload_id,
                error_name,
                message=error_msg,
            )
            # do not mark delivered; do not include in returned list
    return delivered
