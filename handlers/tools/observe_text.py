"""handlers/tools/observe_text.py — user-facing text for observe requests."""
from __future__ import annotations

from conveyor.core.config import Settings
from handlers.ops import _safe_truncate

_OBSERVE_ERROR_HINTS_ZH: dict[str, tuple[str, list[str]]] = {
    "screen_recording_permission_required": (
        "Mac 还没有「屏幕录制」权限（或授权后 agent 未重启）。",
        [
            "系统设置 → 隐私与安全性 → 屏幕录制：同时打开 Conveyor Agent 和 capture-screen-helper",
            "菜单栏 Conveyor Agent →「开启屏幕录制权限…」（会自动定位两个程序）",
            "若弹出提示，选择「退出并重新打开」",
            "菜单栏点 Restart All，再在飞书重试截图",
        ],
    ),
    "screenshot_helper_not_configured": (
        "Mac 未配置截图工具。",
        [
            "确认 .desktop-agent.env 里 CONVEYOR_DESKTOP_SCREENSHOT_HELPER 是绝对路径",
            "重新运行 scripts/setup-desktop-agent.sh 或安装 capture-screen-helper",
        ],
    ),
    "screenshot_helper_not_found": (
        "找不到截图工具可执行文件。",
        [
            "检查 CONVEYOR_DESKTOP_SCREENSHOT_HELPER 路径是否存在",
            "从 capture-your-screen 重新构建并安装 helper",
        ],
    ),
    "screenshot_helper_path_not_absolute": (
        "截图工具路径必须是绝对路径。",
        [
            "把 CONVEYOR_DESKTOP_SCREENSHOT_HELPER 改成类似 /Users/你/.local/bin/capture-screen-helper",
        ],
    ),
    "screenshot_helper_timeout": (
        "截图工具执行超时。",
        ["稍后重试；若反复出现，重启 Conveyor Agent"],
    ),
    "helper_empty_output": (
        "截图工具没有返回结果。",
        ["检查 capture-screen-helper 是否可执行，并查看 ~/Library/Logs/conveyor-desktop-agent.log"],
    ),
    "helper_invalid_json": (
        "截图工具返回了无效数据。",
        ["尝试在终端运行 capture-screen-helper --check-permission --json 排查"],
    ),
    "observe_capture_failed": (
        "Mac 本地截图失败。",
        ["查看 agent 日志；确认屏幕录制权限与 agent 在线"],
    ),
    "capture_failed": (
        "屏幕捕获失败。",
        ["确认屏幕录制权限已授予 capture-screen-helper"],
    ),
    "output_missing": (
        "截图文件没有生成。",
        ["检查磁盘空间与 CONVEYOR_DESKTOP_SCREENSHOT_DIR 是否可写"],
    ),
    "screenshot_too_large": (
        "截图文件超过大小上限。",
        ["可调大 CONVEYOR_DESKTOP_SCREENSHOT_MAX_BYTES，或降低分辨率"],
    ),
}


def _observe_error_hint_zh(error_code: str) -> tuple[str, list[str]]:
    code = (error_code or "").strip()
    if code in _OBSERVE_ERROR_HINTS_ZH:
        return _OBSERVE_ERROR_HINTS_ZH[code]
    return (
        f"截图环节出错（{code or 'unknown'}）。",
        ["用 /observe_status 查看详情；确认 Mac 上 Conveyor Agent 在运行"],
    )


def format_observe_failure(record: dict) -> str:
    """User-facing Chinese explanation when an observe request fails."""
    status = (record.get("status") or "failed").strip()
    req_id = record.get("request_id") or "?"
    user_request = (record.get("user_request") or "").strip()

    if status == "expired":
        lines = [
            "⏱️ 截图请求已过期",
            "",
            f"请求：{req_id}",
            "请在飞书重新发送：截图看看我电脑现在是什么",
        ]
        return _safe_truncate("\n".join(lines))

    if status == "cancelled":
        lines = [
            "🚫 截图请求已取消",
            "",
            f"请求：{req_id}",
        ]
        return _safe_truncate("\n".join(lines))

    error = (record.get("error") or "").strip()
    error_message = (record.get("error_message") or record.get("message") or "").strip()
    summary, steps = _observe_error_hint_zh(error)

    lines = [
        "❌ 截图失败",
        "",
        f"请求：{req_id}",
    ]
    if user_request:
        lines.append(f"内容：{user_request[:120]}")
    lines.append(f"原因：{summary}")
    if error_message and error_message not in summary:
        lines.append(f"详情：{error_message}")
    lines.append("")
    lines.append("你可以这样处理：")
    for step in steps:
        lines.append(f"• {step}")
    return _safe_truncate("\n".join(lines))


def format_observe_upload_failure(
    upload_id: str,
    observe_id: str,
    *,
    status: str,
    error: str | None = None,
) -> str:
    lines = [
        "❌ 缩略图发送失败",
        "",
        f"截图请求：{observe_id}",
        f"上传任务：{upload_id}",
        f"状态：{status}",
    ]
    if error:
        lines.append(f"原因：{error}")
    lines.extend([
        "",
        "你可以这样处理：",
        "• 用 /upload_status 查看上传进度",
        "• 用 /observe_upload 重新申请缩略图",
        "• 确认 Mac 上 Conveyor Agent 在线且屏幕录制权限已开启",
    ])
    return _safe_truncate("\n".join(lines))


def _format_request_summary(record: dict) -> list[str]:
    lines = [
        f"- {record.get('request_id', '?')}: {record.get('status', '?')}",
    ]
    if record.get("created_at"):
        lines.append(f"  created: {record['created_at']}")
    if record.get("user_request"):
        lines.append(f"  request: {record['user_request'][:120]}")
    result = record.get("result")
    if isinstance(result, dict) and record.get("status") == "completed":
        lines.append(f"  screenshot: {result.get('screenshot_id', '?')}")
        sha = result.get("sha256")
        if isinstance(sha, str) and sha:
            lines.append(f"  sha256: {sha[:12]}...")
    error = record.get("error")
    if error and record.get("status") == "failed":
        hint, _ = _observe_error_hint_zh(str(error))
        lines.append(f"  error: {error}")
        lines.append(f"  hint: {hint}")
    return lines


def format_observe_request_created(record: dict, settings: Settings) -> str:
    ttl_minutes = max(1, settings.conveyor_desktop_observe_request_ttl_seconds // 60)
    node_id = record.get("node_id") or settings.conveyor_desktop_node_id or "macbook-payton"
    auto = bool(record.get("auto_upload_thumbnail"))
    if auto:
        lines = [
            "📸 已发起截图请求",
            "",
            f"请求：{record.get('request_id', '?')}",
            f"目标 Mac：{node_id}",
            "",
            "截图完成后会把缩略图发到这里。",
            "高清原图只保存在 Mac 本地。",
        ]
    else:
        lines = [
            "📸 已创建桌面截图请求（仅元数据）",
            "",
            f"请求：{record.get('request_id', '?')}",
            f"目标 Mac：{node_id}",
            f"有效期：{ttl_minutes} 分钟",
            "",
            "Mac agent 会在本地截一张图，只回传元数据，不上传图片。",
        ]
    return _safe_truncate("\n".join(lines))
