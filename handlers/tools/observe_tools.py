"""handlers/tools/observe_tools.py — P5.3 remote observe request tools."""
from __future__ import annotations

import time

from channel.types import InboundMessage
from conveyor.core.config import Settings
from conveyor.desktop.desktop_observe_requests import (
    cancel_observe_request,
    create_observe_request,
    list_recent_observe_requests,
)
from handlers.tools.executors import (
    _format_latest_screenshot_block,
    _safe_truncate,
)
from handlers.tools.observe_text import (
    _OBSERVE_ERROR_HINTS_ZH,
    _observe_error_hint_zh,
    format_observe_failure,
    format_observe_upload_failure,
    _format_request_summary,
    format_observe_request_created,
)
from handlers.tools.upload_tools import (
    upload_temp_dir_configuration_error,
    resolve_upload_temp_dir,
    _format_upload_summary,
    _parse_iso,
    exec_desktop_upload_request,
    exec_desktop_upload_status,
    exec_desktop_upload_cancel,
    exec_desktop_upload_resend,
    exec_desktop_upload_cleanup,
    deliver_completed_uploads,
)

async def exec_desktop_observe_request(
    settings: Settings,
    msg: InboundMessage,
    user_request: str,
    *,
    port: Any = None,
) -> str:
    """Create observe request, optionally with auto thumbnail delivery (P5.4.3).

    - Natural language capture phrases (e.g. 截图看看我电脑现在是什么) trigger preview if enabled.
    - /observe_request --preview forces auto thumbnail.
    - /observe_request --metadata-only forces metadata only.
    - Plain /observe_request follows CONVEYOR_DESKTOP_AUTO_THUMBNAIL_ON_OBSERVE.
    - If preview: polls briefly for observe complete + creates upload via ensure + polls + delivers via send_image.
    - Returns user-friendly text; does not lie about delivery. Timeout says "still processing".
    """
    import asyncio
    import re
    from conveyor.desktop.desktop_observe_requests import (
        create_observe_request,
        get_observe_request,
    )
    from conveyor.desktop.desktop_upload_requests import ensure_upload_request_for_observe, get_upload_request

    text = (user_request or "").strip()
    # Parse flags (support from slash arg or embedded in NL text)
    preview_flag = False
    metadata_only = False
    if re.search(r"--preview\b", text, re.IGNORECASE):
        preview_flag = True
    if re.search(r"--metadata(?:-only)?\b", text, re.IGNORECASE):
        metadata_only = True
        preview_flag = False
    # clean for record
    clean_text = re.sub(r"\s*--(?:preview|metadata(?:-only)?)\b", "", text, flags=re.IGNORECASE).strip() or text

    # Decide auto
    upload_enabled = bool(getattr(settings, "conveyor_desktop_upload_enabled", False))
    auto_on = bool(getattr(settings, "conveyor_desktop_auto_thumbnail_on_observe", True))

    # Heuristic for natural language screenshot request phrases (explicit consent)
    nl_capture_patterns = [
        r"截图看看我电脑现在是什么",
        r"帮我截一下.*mac",
        r"看一下.*(macbook|mac|电脑|屏幕)",
        r"take a screenshot",
        r"request.*screenshot",
        r"capture.*(screen|desktop|mac)",
        r"screenshot.*(my|on).* (mac|desktop|screen)",
        r"截图",
        r"截屏",
    ]
    is_nl_capture = any(re.search(p, text, re.IGNORECASE) for p in nl_capture_patterns)

    auto_upload = False
    if metadata_only:
        auto_upload = False
    elif preview_flag:
        auto_upload = upload_enabled
    elif is_nl_capture:
        auto_upload = upload_enabled and auto_on
    else:
        # plain /observe_request or other
        auto_upload = upload_enabled and auto_on

    auto_delivery = auto_upload

    result = create_observe_request(
        settings, msg, clean_text,
        auto_upload_thumbnail=auto_upload,
        auto_delivery=auto_delivery,
    )
    if not result.get("ok"):
        error = result.get("error", "observe_unavailable")
        message = result.get("message") or "Remote observe is unavailable."
        lines = [
            "Desktop observe request failed",
            "",
            f"Reason: {error}",
            message,
            "",
            "Checks:",
            "- Desktop node enabled",
            "- Desktop agent online (`python desktop_agent.py --poll-observe` on Mac)",
            "- Screenshot helper configured (absolute path)",
            "- Pending request count below limit",
        ]
        return _safe_truncate("\n".join(lines))

    record = result.get("request") or {}
    req_id = record.get("request_id")

    if not auto_upload:
        # metadata only path (or upload disabled)
        if upload_enabled is False and auto_on:
            # created but auto disabled by config
            base = format_observe_request_created(record, settings)
            return _safe_truncate(
                base + "\n\n缩略图自动回传已关闭（CONVEYOR_DESKTOP_UPLOAD_ENABLED=false）。"
            )
        return format_observe_request_created(record, settings)

    # Preview path: if upload still disabled here (race?), fallback
    if not upload_enabled:
        base = format_observe_request_created(record, settings)
        return _safe_truncate(base + "\n\n缩略图自动回传未开启（上传功能关闭）。")

    # Now attempt wait-for-complete + auto upload + deliver (Option 1)
    # Do not block forever.
    timeout = int(getattr(settings, "conveyor_desktop_auto_thumbnail_timeout_seconds", 45) or 45)
    start = time.time()
    completed_obs = None
    while time.time() - start < timeout:
        cur = get_observe_request(settings, req_id) if req_id else None
        if cur and cur.get("status") == "completed":
            completed_obs = cur
            break
        if cur and cur.get("status") in ("failed", "expired", "cancelled"):
            return format_observe_failure(cur)
        await asyncio.sleep(0.8)
    if not completed_obs:
        base = format_observe_request_created(record, settings)
        return _safe_truncate(
            base + "\n\n截图还在处理中。\n"
            "可用 /observe_status 或 /upload_status 查看进度。"
        )

    # Create (idempotent) upload request
    upl_res = ensure_upload_request_for_observe(
        settings,
        completed_obs,
        created_by_channel=msg.channel,
        created_by_chat_id=msg.chat_id,
        created_by_operator_id=msg.operator_id,
    )
    if not upl_res.get("ok"):
        base = format_observe_request_created(record, settings)
        return _safe_truncate(
            base + f"\n\n截图已完成，但缩略图上传任务未创建：{upl_res.get('error')}。"
            "\n可用 /observe_upload 重试。"
        )
    upl = upl_res.get("request") or {}
    upl_id = upl.get("upload_id")

    # Poll upload complete briefly (agent will process via its poll loop)
    upload_poll_start = time.time()
    upload_poll_timeout = min(30, max(5, timeout - int(time.time() - start)))
    completed_upl = None
    while time.time() - upload_poll_start < upload_poll_timeout:
        cur_u = get_upload_request(settings, upl_id) if upl_id else None
        if cur_u and cur_u.get("status") == "completed":
            completed_upl = cur_u
            break
        if cur_u and cur_u.get("status") in ("failed", "expired", "cancelled"):
            return format_observe_upload_failure(
                upl_id or "?",
                req_id or "?",
                status=str(cur_u.get("status") or "failed"),
                error=str(cur_u.get("error") or "") or None,
            )
        await asyncio.sleep(0.8)

    base_msg = format_observe_request_created(record, settings)

    if not completed_upl:
        # Upload request created, will be processed by agent; delivery may happen later via status or next event
        return _safe_truncate(
            base_msg + "\n\n缩略图准备好后会发到这里。"
        )

    # Try immediate delivery using helper (only to this chat)
    if port is not None:
        try:
            delivered = await deliver_completed_uploads(
                settings,
                port=port,
                msg=msg,
                only_chat_id=msg.chat_id,
                only_upload_id=upl_id,
                limit=1,
            )
            if delivered:
                return _safe_truncate(base_msg + "\n\n✅ 缩略图已发送。")
        except Exception:
            # delivery failure will be marked by helper; fall through to will-send
            pass

    return _safe_truncate(
        base_msg + "\n\n缩略图准备好后会发到这里。"
    )


async def exec_desktop_observe_status(settings: Settings, _arg: str) -> str:
    from conveyor.desktop.desktop_screenshot import latest_screenshot_metadata
    from nodes.registry import list_nodes
    from nodes.types import NodeStatus, NodeType

    lines = [
        "Desktop Observe Status (P5.4)",
        "",
        "This command does not capture a screenshot or upload.",
        "Use /observe_request (or NL capture phrases) to create a remote observe request.",
        "Use /observe_preview or screenshot phrases (e.g. 截图看看我电脑现在是什么) for auto thumbnail.",
        "Mac agent must run: python desktop_agent.py --poll-observe",
        "P5.4 thumbnail upload available when CONVEYOR_DESKTOP_UPLOAD_ENABLED=true.",
        "Auto thumbnail on explicit request: CONVEYOR_DESKTOP_AUTO_THUMBNAIL_ON_OBSERVE (default true).",
        "",
    ]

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

    recent = list_recent_observe_requests(settings, limit=5)
    if recent:
        lines.append("Recent observe requests:")
        for record in recent:
            lines.extend(_format_request_summary(record))
        lines.append("")
    else:
        lines.append("Recent observe requests: (none)")
        lines.append("")

    latest = latest_screenshot_metadata(settings)
    lines.extend(_format_latest_screenshot_block(latest))
    return _safe_truncate("\n".join(lines))


async def exec_desktop_observe_cancel(settings: Settings, arg: str) -> str:
    request_id = (arg or "").strip()
    if not request_id:
        return "用法: /observe_cancel <request_id>"
    result = cancel_observe_request(settings, request_id)
    if not result.get("ok"):
        return _safe_truncate(
            f"Cancel failed: {result.get('error', 'unknown')} "
            f"(status={result.get('status', '?')})"
        )
    record = result.get("request") or {}
    return _safe_truncate(
        f"Observe request cancelled: {record.get('request_id', request_id)}"
    )
