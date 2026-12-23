"""Nodes, Computer Use, observe and upload command handlers."""
from __future__ import annotations

import asyncio

_COMPUTER_TASKS: set[asyncio.Task] = set()

# ---- Execution nodes / Computer Use --------------------------------------

async def _nodes(msg, port, _runner, settings, _arg):
    """List known execution nodes (VPS + optional Mac desktop agent)."""
    from handlers.tools.runner import run_tool
    text = await run_tool(settings, "nodes.status", "")
    if msg.channel == "feishu" and hasattr(port, "send_card"):
        try:
            from channel.feishu_cards import node_status_card
            await port.send_card(msg, node_status_card(text))
        except Exception:
            pass
    await port.reply(msg, text)


async def _node_status(msg, port, _runner, settings, _arg):
    """Alias of /nodes. Same text + same Feishu card."""
    await _nodes(msg, port, _runner, settings, _arg)


async def _computer_status(msg, port, _runner, settings, _arg):
    """Metadata-only status for the local Mac Computer Use agent."""
    from handlers.tools.runner import run_tool
    text = await run_tool(settings, "computer.status", _arg or "")
    if msg.channel == "feishu" and hasattr(port, "send_card"):
        try:
            from channel.feishu_cards import computer_status_card
            await port.send_card(msg, computer_status_card(text))
        except Exception:
            pass
    await port.reply(msg, text)


async def _computer_task(msg, port, _runner, settings, _arg):
    """Run a hands-free Computer Use task via Codex + local cua-driver.

    Requires Direct mode (armed via /computer_arm or CONVEYOR_COMPUTER_ALWAYS_DIRECT=true).
    """
    from handlers.tools.executors import prepare_computer_task

    goal = (_arg or "").strip()
    idempotency_key = (
        f"{msg.channel}:{msg.chat_id}:{msg.message_id}"
        if msg.message_id else ""
    )
    prepared = prepare_computer_task(
        settings,
        goal,
        operator_id=msg.operator_id,
        chat_id=msg.chat_id,
        channel=msg.channel,
        idempotency_key=idempotency_key,
    )
    if not prepared.get("ok"):
        await port.reply(msg, str(prepared.get("message") or prepared.get("error") or "任务创建失败"))
        return
    task_id = str(prepared.get("task_id") or "")
    if prepared.get("deduplicated"):
        await port.reply(msg, f"任务 {task_id} 已接收，忽略重复消息。")
        return

    await _launch_computer_task(msg, port, settings, goal, task_id)


async def _launch_computer_task(msg, port, settings, goal: str, task_id: str, *, retry_of: str = ""):
    """Start one prepared task in the background and acknowledge it."""
    from handlers.tools.executors import exec_computer_task
    from conveyor.desktop.desktop_computer_requests import set_task_status

    async def finish() -> None:
        try:
            text = await exec_computer_task(settings, goal, task_id=task_id)
        except asyncio.CancelledError:
            set_task_status(
                settings,
                task_id,
                "stopped",
                blocked_reason="executor_cancelled",
                only_if_running=True,
            )
            raise
        except Exception as exc:  # pragma: no cover - defensive channel guard
            set_task_status(
                settings,
                task_id,
                "error",
                blocked_reason=f"executor_error:{type(exc).__name__}",
                only_if_running=True,
            )
            text = f"❌ Computer Use 任务 {task_id} 执行失败: {type(exc).__name__}"
        await port.reply(msg, text)

    background = asyncio.create_task(finish())
    _COMPUTER_TASKS.add(background)
    background.add_done_callback(_COMPUTER_TASKS.discard)
    await port.reply(
        msg,
        f"🖥 Computer Use 任务 {task_id} 已开始执行。"
        + (f"\n重试来源: {retry_of}" if retry_of else "")
        + "\n"
        "可发送 /computer_status 查看状态，或 /computer_stop 立即停止。",
    )


async def _computer_retry(msg, port, _runner, settings, _arg):
    """Retry/resume a terminal task from a fresh observation."""
    from handlers.tools.executors import prepare_computer_retry

    idempotency_key = (
        f"{msg.channel}:{msg.chat_id}:{msg.message_id}"
        if msg.message_id else ""
    )
    prepared = prepare_computer_retry(
        settings,
        (_arg or "").strip(),
        operator_id=msg.operator_id,
        chat_id=msg.chat_id,
        channel=msg.channel,
        idempotency_key=idempotency_key,
    )
    if not prepared.get("ok"):
        await port.reply(msg, str(prepared.get("message") or prepared.get("error") or "重试失败"))
        return
    task_id = str(prepared.get("task_id") or "")
    if prepared.get("deduplicated"):
        await port.reply(msg, f"重试任务 {task_id} 已接收，忽略重复消息。")
        return
    task = prepared.get("task") or {}
    await _launch_computer_task(
        msg,
        port,
        settings,
        str(prepared.get("goal") or task.get("goal") or ""),
        task_id,
        retry_of=str(task.get("retry_of") or ""),
    )


async def _computer_stop(msg, port, _runner, settings, _arg):
    """Cancel the active Computer Use task immediately (kill switch)."""
    from handlers.tools.runner import run_tool
    text = await run_tool(settings, "computer.stop", _arg or "")
    await port.reply(msg, text)


async def _computer_screenshot(msg, port, _runner, settings, _arg):
    """One-off observe/screenshot of the desktop via computer-use backend."""
    from handlers.tools.runner import run_tool
    text = await run_tool(settings, "computer.observe", _arg or "")
    await port.reply(msg, text)


async def _computer_observe(msg, port, _runner, settings, _arg):
    """Alias of /computer_screenshot — one-off desktop observation."""
    await _computer_screenshot(msg, port, _runner, settings, _arg)


async def _computer_action(msg, port, _runner, settings, _arg):
    """Execute a single allow-listed desktop action from a JSON payload."""
    from handlers.tools.runner import run_tool
    text = await run_tool(settings, "computer.action", _arg or "")
    await port.reply(msg, text)


async def _computer_arm(msg, port, _runner, settings, _arg):
    """Arm Direct (hands-free) mode for a TTL.

    Requires USE + DIRECT enabled. No effect if ALWAYS_DIRECT is already on
    (and both flags are set).
    """
    from conveyor.desktop.desktop_computer_requests import (
        arm_direct_mode,
        arm_remaining_seconds,
        is_direct_mode_active,
    )

    if not settings.conveyor_computer_use_enabled:
        await port.reply(
            msg,
            "⚠️ Computer Use 功能未启用 (CONVEYOR_COMPUTER_USE_ENABLED=false)。\n"
            "先在 .env 或环境开启后再 arm。",
        )
        return
    if not settings.conveyor_computer_direct_enabled:
        await port.reply(
            msg,
            "⚠️ Direct 模式开关未启用 (CONVEYOR_COMPUTER_DIRECT_ENABLED=false)。\n"
            "status/观察就绪只需 USE；arm/task/action 还需要 DIRECT_ENABLED=true。",
        )
        return
    if settings.conveyor_computer_always_direct and is_direct_mode_active(settings):
        await port.reply(
            msg,
            "✅ Always-Direct 已启用 (CONVEYOR_COMPUTER_ALWAYS_DIRECT=true)，无需 arm。\n"
            "/computer_task 现在即可直接操作电脑。",
        )
        return

    minutes = 30
    raw = (_arg or "").strip()
    if raw.isdigit():
        minutes = max(1, min(1440, int(raw)))
    res = arm_direct_mode(settings, minutes)
    if res.get("ok"):
        await port.reply(
            msg,
            f"🔓 Direct 模式已启用，TTL {minutes} 分钟 (约 {arm_remaining_seconds(settings)}s 剩余)。\n"
            "/computer_task 现在可直接操作电脑，到期自动失效。",
        )
    else:
        await port.reply(msg, f"⚠️ 启用 Direct 模式失败: {res.get('error', '未知错误')}")


async def _computer_log(msg, port, _runner, settings, _arg):
    """Show Computer Use task trajectory / recent tasks."""
    from conveyor.desktop.desktop_computer_requests import (
        get_computer_task,
        list_recent_computer_tasks,
    )
    from pathlib import Path

    task_id = (_arg or "").strip()
    if not task_id:
        tasks = list_recent_computer_tasks(settings, limit=1)
        if tasks:
            task_id = tasks[0]["task_id"]

    if task_id:
        task = get_computer_task(settings, task_id)
        if not task:
            await port.reply(msg, f"未找到任务 {task_id}")
            return
        traj_path = Path(settings.codex_memory_root) / "computer" / "trajectories" / f"{task_id}.jsonl"
        lines = [
            f"任务: {task_id}",
            f"状态: {task.get('status')}",
            f"目标: {task.get('goal')}",
            f"Attempt: {task.get('attempt', 1)}",
            f"重试来源: {task.get('retry_of') or '无'}",
            f"轨迹文件: {traj_path}",
            "",
            "最近步骤摘要 (最多 10 步):",
        ]
        trajectory = task.get("trajectory", []) or []
        last_n = trajectory[-10:]
        for step in last_n:
            ts = step.get("ts", "")
            atype = step.get("action_type", "?")
            redacted = step.get("action_redacted", {})
            result = "ok" if step.get("result_ok") else "fail"
            err = f" (error: {step.get('error')})" if step.get("error") else ""
            lines.append(f"  [{ts}] {atype} {redacted} -> {result}{err}")
        await port.reply(msg, "\n".join(lines))
        return

    tasks = list_recent_computer_tasks(settings, limit=10)
    if not tasks:
        await port.reply(msg, "暂无 computer 任务记录。先 /computer_arm 再 /computer_task。")
        return
    lines = ["最近 computer 任务:"]
    for t in tasks:
        lines.append(f"  {t.get('task_id')} {t.get('status')} — {t.get('goal')}")
    await port.reply(msg, "\n".join(lines))


async def _desktop_screenshot_status(msg, port, _runner, settings, _arg):
    """Read-only desktop screenshot observe status (P5.4)."""
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.screenshot.status", _arg or "", runner=_runner,
    )


async def _observe_request(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.observe.request", arg or msg.text.strip(), runner=runner,
    )


async def _observe_preview(msg, port, runner, settings, arg):
    """Handler for /observe_preview and /screenshot_preview (P5.4.3 auto thumbnail)."""
    from handlers.tools.runner import _invoke_tool
    preview_arg = (arg or "").strip()
    if preview_arg:
        preview_arg = f"--preview {preview_arg}"
    else:
        preview_arg = "--preview"
    await _invoke_tool(
        msg, port, settings, "desktop.observe.request", preview_arg, runner=runner,
    )


async def _observe_status(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.observe.status", arg or "", runner=runner,
    )


async def _observe_cancel(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.observe.cancel", arg or "", runner=runner,
    )


async def _observe_upload(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.upload.request", arg or "", runner=runner,
    )


async def _screenshot_upload(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.upload.request", arg or "", runner=runner,
    )


async def _upload_status(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.upload.status", arg or "", runner=runner,
    )


async def _upload_resend(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.upload.resend", arg or "", runner=runner,
    )


async def _upload_cancel(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.upload.cancel", arg or "", runner=runner,
    )


async def _upload_cleanup(msg, port, runner, settings, arg):
    from handlers.tools.runner import _invoke_tool
    await _invoke_tool(
        msg, port, settings, "desktop.upload.cleanup", arg or "", runner=runner,
    )
