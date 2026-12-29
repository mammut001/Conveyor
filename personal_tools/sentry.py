"""personal_tools/sentry.py — Always-On Teammate & Proactive Sentry Engine.

Continuously and autonomously monitors host health, system services, error log
bursts, git worktrees, and GitHub CI. Features intelligent state tracking,
fingerprint-based deduplication, cooldown gates, and multi-channel delivery
(Telegram, Feishu, Web).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

from conveyor.core.config import Settings
from personal_tools.base import DangerLevel, PersonalTool, ToolResult
from conveyor.core.redaction import truncate
from personal_tools.sentry_state import (
    STATE_FILE,
    SOURCE_LABELS,
    SEVERITY_LABELS,
    PAUSE_HOURS_HINT,
    SentryAlert,
    SentryState,
    parse_pause_hours,
    resolve_source_names,
    unknown_source_text,
)
from personal_tools.sentry_checks import (
    _UNIT_STATES,
    _UNIT_SUBSTATES,
    _UNIT_RESULTS,
    _describe_unit_state,
    check_disk_space,
    _GENERIC_THREAD_NAMES,
    _LINUX_COMM_MAX,
    _program_name,
    _sample_cpu_percent,
    _top_cpu_processes,
    check_cpu_and_load,
    _TRANSIENT_STATES,
    _RESTART_SETTLE_SECONDS,
    _is_passing_restart,
    check_services,
    _SSH_SCANNER_MARKERS,
    _JOURNAL_PREFIX_RE,
    _FIRST_LINE_SAMPLE_MAX,
    _is_ssh_scanner_noise,
    check_log_error_spikes,
    check_repo_git,
    check_github_ci,
)

logger = logging.getLogger("conveyor.sentry")

# -----------------------------------------------------------------------------
# Patrol & Alert Delivery
# -----------------------------------------------------------------------------

def is_sentry_due(settings: Settings, state: SentryState) -> bool:
    """Check if enough time has passed since the last sentry patrol."""
    if not state.last_patrol_at:
        return True
    try:
        last_dt = datetime.fromisoformat(state.last_patrol_at)
        interval = getattr(settings, "sentry_interval_seconds", 300)
        return (datetime.now(timezone.utc) - last_dt).total_seconds() >= interval
    except Exception:
        return True


def run_sentry_patrol(
    settings: Settings,
    *,
    force: bool = False,
    dry_run: bool = False,
    check_due: bool = False,
) -> tuple[list[SentryAlert], list[SentryAlert]]:
    """Execute a full sentry patrol across all host and repo checkers.

    Returns (alerts_to_deliver, suppressed_alerts).
    """
    if not getattr(settings, "teammate_enabled", True) and not force:
        return [], []

    state = SentryState.load(settings)
    if state.is_effective_paused() and not force:
        logger.debug("Sentry patrol skipped: teammate alerts are paused.")
        return [], []

    if check_due and not force and not is_sentry_due(settings, state):
        logger.debug("Sentry patrol skipped: not due yet.")
        return [], []

    cooldown = getattr(settings, "sentry_cooldown_seconds", 7200)
    raw_alerts: list[SentryAlert] = []

    # Run all checkers
    raw_alerts.extend(check_disk_space(settings))
    raw_alerts.extend(check_cpu_and_load(settings))
    raw_alerts.extend(check_services(settings))
    raw_alerts.extend(check_log_error_spikes(settings))
    raw_alerts.extend(check_repo_git(settings))
    raw_alerts.extend(check_github_ci(settings))

    to_deliver: list[SentryAlert] = []
    suppressed: list[SentryAlert] = []

    for alert in raw_alerts:
        # Check muted sources (a stored short name matches host.<name> too).
        if state.source_is_muted(alert.source):
            suppressed.append(alert)
            continue
        # Check cooldown
        if not force and not state.can_alert(alert.fingerprint, cooldown):
            suppressed.append(alert)
            continue

        to_deliver.append(alert)
        if not dry_run:
            state.record_alert(alert)

    if not dry_run:
        state.last_patrol_at = datetime.now(timezone.utc).isoformat()
        # Pause and mute belong to the owner. Reload them so a command that
        # landed while the checks were running is not overwritten.
        current = SentryState.load(settings)
        current.last_patrol_at = state.last_patrol_at
        current.last_alert_at = state.last_alert_at
        current.recent_alerts = state.recent_alerts
        current.total_alerts_count = state.total_alerts_count
        current.save(settings)

    return to_deliver, suppressed


def format_alert_text(alert: SentryAlert) -> str:
    """Format alert into a clean, actionable Markdown message."""
    icon = "🚨" if alert.severity == "critical" else ("⚠️" if alert.severity == "warning" else "ℹ️")
    lines = [
        f"{icon} **【全天候守护·主动预警】{alert.title}**",
        "──────────────────────",
        alert.summary,
    ]
    if alert.suggested_actions:
        lines.append("\n👉 **推荐快速操作：**")
        for act in alert.suggested_actions:
            lines.append(f"• `{act['command']}` — {act['label']}")

    label = SOURCE_LABELS.get(alert.source)
    source = f"{label} {alert.source}" if label else alert.source
    lines.append(f"\n*（来源：{source} · 发送 `/teammate pause` 可暂停提醒）*")
    return "\n".join(lines)


def deliver_sentry_alerts(
    settings: Settings,
    alerts: list[SentryAlert],
    *,
    dry_run: bool = False,
) -> int:
    """Deliver proactively generated sentry alerts to configured channels."""
    if not alerts:
        return 0

    delivered = 0
    for alert in alerts:
        text = format_alert_text(alert)

        if dry_run:
            logger.info("[dry-run] Would deliver proactive alert: %s", alert.title)
            delivered += 1
            continue

        # Same channels, same helpers as every other owner-facing message.
        sent = send_owner_message(settings, text, label=alert.title)
        delivered += sent
        if not sent and _owner_channel_configured(settings):
            _release_cooldown(settings, alert.fingerprint)

    return delivered


def _owner_channel_configured(settings: Settings) -> bool:
    telegram = getattr(settings, "telegram_allowed_user_id", None) and getattr(settings, "telegram_bot_token", None)
    feishu = getattr(settings, "lark_allowed_open_id", None) and getattr(settings, "lark_app_id", None)
    return bool(telegram or feishu)


def _release_cooldown(settings: Settings, fingerprint: str) -> None:
    """Forget that an alert was sent when no channel accepted it.

    The patrol starts the cooldown before delivery; without this a failed send
    (for example a Telegram 502) hides the alert for the whole cooldown.
    The next patrol tries again.
    """
    try:
        state = SentryState.load(settings)
        if state.last_alert_at.pop(fingerprint, None) is not None:
            state.save(settings)
        logger.warning("Alert %s was not delivered; it will be retried on the next patrol", fingerprint)
    except Exception as exc:
        logger.error("Could not release cooldown for %s: %s", fingerprint, exc)


def _label_suffix(label: str) -> str:
    return f": {label}" if label else ""


def send_owner_telegram(settings: Settings, text: str, *, label: str = "") -> bool:
    """Deliver one plain message to the owner on Telegram. Never raises.

    Shared by the sentry alerts, the goal notifications and anything else that
    only needs to tell the operator something in Chinese.
    """
    chat_id = getattr(settings, "telegram_allowed_user_id", None)
    if not chat_id or not getattr(settings, "telegram_bot_token", None):
        return False
    from scripts.telegram_api import send_message
    for attempt in range(2):
        try:
            send_message(settings, text, chat_id=int(chat_id))
            logger.info("Delivered message to Telegram user %s%s", chat_id, _label_suffix(label))
            return True
        except Exception as exc:
            if attempt == 0 and is_transient_send_error(exc):
                logger.warning("Telegram send failed (%s); retrying once", exc)
                time.sleep(_TELEGRAM_RETRY_SECONDS)
                continue
            logger.error("Failed to send message to Telegram: %s", exc)
            return False
    return False


_TELEGRAM_RETRY_SECONDS = 3.0


def is_transient_send_error(exc: BaseException) -> bool:
    """A 5xx/429 answer or a network failure: worth one more try."""
    import urllib.error

    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 429
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


_is_transient_send_error = is_transient_send_error


def send_owner_feishu(settings: Settings, text: str, *, label: str = "") -> bool:
    """Deliver one plain message to the owner on Feishu. Never raises."""
    open_id = getattr(settings, "lark_allowed_open_id", None)
    if not open_id or not getattr(settings, "lark_app_id", None):
        return False
    try:
        sent = _send_feishu_text(settings, open_id, text)
        if sent is False:
            return False
        logger.info("Delivered message to Feishu user %s%s", open_id, _label_suffix(label))
        return True
    except Exception as exc:
        logger.debug("Feishu message delivery fallback/skip: %s", exc)
        return False


def send_owner_message(settings: Settings, text: str, *, label: str = "") -> int:
    """Deliver one plain message on every configured owner channel.

    Returns how many channels accepted it (0..2); a failing channel is logged and
    skipped, never raised, so one broken channel cannot stop the others.
    """
    delivered = 0
    if send_owner_telegram(settings, text, label=label):
        delivered += 1
    if send_owner_feishu(settings, text, label=label):
        delivered += 1
    return delivered


def _feishu_code(payload: dict) -> int:
    """Feishu business code. Non-numeric values count as a failure."""
    try:
        return int(payload.get("code", 0))
    except (TypeError, ValueError):
        return -1


def _read_feishu_json(resp) -> dict:
    data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("飞书接口返回异常")
    return data


def _send_feishu_text(settings: Settings, open_id: str, text: str) -> None:
    """Send a plain text message to one Feishu open_id via OpenAPI.

    Raises when there is no tenant token or the reply code is non-zero.
    The error text never includes the token or the app secret.
    """
    import urllib.request
    token_url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    req_data = json.dumps({
        "app_id": settings.lark_app_id,
        "app_secret": settings.lark_app_secret,
    }).encode("utf-8")
    req = urllib.request.Request(token_url, data=req_data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        res = _read_feishu_json(resp)
    token = res.get("tenant_access_token")
    token_code = _feishu_code(res)
    if token_code != 0 or not token:
        raise RuntimeError(f"飞书租户令牌获取失败（code={token_code}）")

    msg_url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"
    content = json.dumps({"text": text})
    payload = json.dumps({
        "receive_id": open_id,
        "msg_type": "text",
        "content": content,
    }).encode("utf-8")
    send_req = urllib.request.Request(
        msg_url,
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(send_req, timeout=10) as resp:
        reply = _read_feishu_json(resp)
    reply_code = _feishu_code(reply)
    if reply_code != 0:
        raise RuntimeError(f"飞书发信失败（code={reply_code}）")


# -----------------------------------------------------------------------------
# Teammate Command Interface
# -----------------------------------------------------------------------------

def teammate_status_text(settings: Settings) -> str:
    """Generate comprehensive status text for /teammate command."""
    state = SentryState.load(settings)
    is_paused = state.is_effective_paused()
    status_emoji = "⏸️ 已暂停" if is_paused else "🟢 巡检中"

    interval = getattr(settings, "sentry_interval_seconds", 300)
    cooldown = getattr(settings, "sentry_cooldown_seconds", 7200)

    last_patrol = state.last_patrol_at[:19].replace("T", " ") if state.last_patrol_at else "尚未执行"

    services_str = ", ".join(getattr(settings, "sentry_monitored_services", ()))

    lines = [
        "🛡️ **全天候智能体队友**",
        f"• 运行状态: {status_emoji}",
        f"• 巡检周期: 每 {interval} 秒 ({interval // 60} 分钟)",
        f"• 告警防骚扰冷却: {cooldown // 3600} 小时",
        f"• 上次巡检: {last_patrol}",
        f"• 累计触发告警: {state.total_alerts_count} 次",
        "",
        "📋 **守护巡检模块矩阵：**",
        f"• 💾 磁盘空间守护 (使用率 > {getattr(settings, 'sentry_disk_threshold_pct', 90)}% 或可用 < {getattr(settings, 'sentry_disk_threshold_gb', 3)} GB)",
        f"• ⚡ CPU 与异常进程守护 (系统负载比例 > {getattr(settings, 'sentry_load_threshold_ratio', 2.0)}x)",
        f"• 🛠️ 系统服务巡检 ({services_str or '无'})",
        f"• 📜 错误日志激增检测 (10分钟错误数 >= {getattr(settings, 'sentry_error_burst_threshold', 5)})",
        "• 📦 代码改动与自动构建守护",
    ]

    if state.muted_sources:
        lines.append(f"\n🔇 **已静音告警源：** {', '.join(state.muted_sources)}")

    if state.recent_alerts:
        lines.append("\n🕒 **最近触发的守护预警：**")
        for a in state.recent_alerts[:3]:
            ts = a.get("created_at", "")[:16].replace("T", " ")
            lines.append(f"• [{ts}] {a.get('title', '告警')}：{truncate(a.get('summary', ''), 60)}")

    lines.extend([
        "",
        "💡 **快捷操作：**",
        "• `/teammate check` — 立即对全系统执行一次巡检",
        "• `/teammate pulse` — 生成今日晨会早报或晚间小结",
        "• `/teammate pause [小时]` — 暂停主动预警推送",
        "• `/teammate resume` — 恢复主动巡检",
        "• `/teammate mute <source>` — 静音指定告警源 (如 disk, cpu, logs)",
    ])
    return "\n".join(lines)


def _report_timezone(settings: Settings):
    """Zone the pulse already uses: the configured user zone, otherwise UTC."""
    user_tz = getattr(settings, "user_timezone", "America/Toronto")
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(user_tz)
    except Exception:
        return timezone.utc


def _alerts_on_report_day(alerts: list[dict], tz, now: datetime) -> list[dict]:
    """Alerts whose timestamp falls on ``now``'s date in the report timezone."""
    today = now.astimezone(tz).date()
    matched: list[dict] = []
    for item in alerts:
        if not isinstance(item, dict):
            continue
        raw = item.get("created_at")
        if not raw:
            continue
        try:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if stamp.astimezone(tz).date() == today:
            matched.append(item)
    return matched


def teammate_daily_pulse(
    settings: Settings,
    mode: str = "auto",
    operator_id: str = "",
) -> str:
    """Generate an autonomous morning standup or evening summary pulse."""
    now = datetime.now(timezone.utc)
    report_tz = _report_timezone(settings)
    if mode in ("auto", ""):
        loc_hour = now.astimezone(report_tz).hour
        mode = "morning" if loc_hour < 14 else "evening"

    is_morning = mode == "morning"
    icon = "🌅" if is_morning else "🌇"
    title = "【智能体队友·今日早报与晨会】" if is_morning else "【智能体队友·今日晚报与总结】"

    lines = [
        f"{icon} **{title}**",
        "──────────────────────",
    ]

    # 1. Host Health Snapshot
    try:
        load1, _, _ = os.getloadavg()
        cpus = os.cpu_count() or 1
        load_ratio = load1 / cpus
    except Exception:
        load1, load_ratio = 0.0, 0.0

    disk_free_gb = 0.0
    try:
        usage = shutil.disk_usage(settings.codex_workspace_root)
        disk_free_gb = usage.free / (1024 ** 3)
    except Exception:
        pass

    state = SentryState.load(settings)
    active_status = "🟢 巡检活跃" if not state.is_effective_paused() else "⏸️ 预警已暂停"
    lines.append("🛡️ **系统与哨兵健康状态：**")
    lines.append(f"• 哨兵状态: {active_status} · 累计处置告警: {state.total_alerts_count} 次")
    lines.append(f"• 1分钟负载: {load1:.2f} ({load_ratio:.1f}x) · 工作区可用空间: {disk_free_gb:.1f} GB")

    # 2. Workspace & Git Snapshot
    ws = settings.codex_workspace_root
    if ws.exists() and (ws / ".git").exists():
        try:
            branch_res = subprocess.run(
                ["git", "-C", str(ws), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, timeout=3,
            )
            branch = branch_res.stdout.strip() if branch_res.returncode == 0 else "main"
            diff_res = subprocess.run(
                ["git", "-C", str(ws), "status", "--porcelain"],
                capture_output=True, text=True, timeout=3,
            )
            dirty_count = len([l for l in diff_res.stdout.splitlines() if l.strip()]) if diff_res.returncode == 0 else 0
            lines.append(f"• 当前分支: `{branch}` · 未提交改动: {dirty_count} 项")
        except Exception:
            pass

    # 3. Agenda / Tasks / Reminders
    if is_morning:
        lines.append("\n📋 **今日日程与重点提醒：**")
        try:
            from personal_tools.store import PersonalToolsStore
            store = PersonalToolsStore(settings)
            due = store.list_due_deliverable_reminders()
            if due:
                lines.append(f"• 待交付提醒: 共 {len(due)} 项")
                for r in due[:3]:
                    lines.append(f"  - ⏰ #{r.id}: {truncate(r.text, 40)}")
            else:
                lines.append("• 暂无待交付的紧急提醒")
        except Exception:
            pass

        try:
            from personal_tools.store import PersonalToolsStore
            store = PersonalToolsStore(settings)
            watches = store.list_topic_watches(operator_id=operator_id or "default")
            if watches:
                lines.append(f"• 关注中的外部话题: {len(watches)} 个")
                for w in watches[:3]:
                    lines.append(f"  - 🔍 {w['topic']}")
        except Exception:
            pass

        lines.extend([
            "\n💡 **今日开工建议：**",
            "• 发送 `/plan_today` 获取智能体为您规划的今日优先事项",
            "• 发送 `/teammate check` 可执行实时全系统巡检",
        ])
    else:
        lines.append("\n📊 **今日工作与状态总结：**")
        today_alerts = _alerts_on_report_day(state.recent_alerts, report_tz, now)
        if today_alerts:
            lines.append(f"• 今日守护处置事件: {len(today_alerts)} 条")
            for a in today_alerts[:2]:
                lines.append(f"  - [{SOURCE_LABELS.get(a.get('source'), a.get('source'))}] {a.get('title')}")
        else:
            lines.append("• 今日系统平稳运行，未发生严重报警")

        lines.extend([
            "\n🌙 **夜间值守就绪：**",
            "• 全天候智能体队友已接管夜间监控，将持续监测系统负载、服务故障与 CI 构建状态。",
            "• 祝您度过轻松愉快的夜晚！",
        ])

    return "\n".join(lines)


def _shown_source(name: str) -> str:
    """Resolved source keys for a reply, or the typed name when none match."""
    return "、".join(resolve_source_names(name)) or name.strip().lower()


def run_teammate_command(settings: Settings, arg: str) -> str:
    """Handle /teammate and /sentry subcommands."""
    parts = arg.strip().split()
    subcmd = parts[0].lower() if parts else "status"

    state = SentryState.load(settings)

    if subcmd in ("status", ""):
        return teammate_status_text(settings)

    elif subcmd in ("pulse", "standup", "daily"):
        mode = parts[1].lower() if len(parts) > 1 else "auto"
        return teammate_daily_pulse(settings, mode=mode)

    elif subcmd in ("check", "run", "patrol"):
        alerts, suppressed = run_sentry_patrol(settings, force=True, dry_run=True)
        lines = ["🛡️ **实时系统巡检完成**\n"]
        if not alerts and not suppressed:
            lines.append("✅ **全系统指标健康正常，未发现任何异常或报警。**")
            lines.append(f"• 磁盘、CPU 负载、核心服务及错误日志均处于安全范围内。")
        else:
            if alerts:
                lines.append(f"🚨 **发现 {len(alerts)} 项需要关注的异常：**\n")
                for a in alerts:
                    lines.append(f"• **{a.title}**（{SEVERITY_LABELS.get(a.severity, a.severity)}）\n  {a.summary}")
            if suppressed:
                lines.append(f"\nℹ️ 另有 {len(suppressed)} 项处于冷却或静音期的报警。")
        return "\n".join(lines)

    elif subcmd == "pause":
        raw = parts[1] if len(parts) > 1 else None
        hours = parse_pause_hours(raw)
        if hours is None:
            return PAUSE_HOURS_HINT
        until_iso = state.pause(hours)
        state.save(settings)
        until_display = until_iso[:16].replace("T", " ")
        return f"⏸️ 已暂停全天候队友主动提醒（持续 {hours:g} 小时，至 {until_display} UTC）。发送 `/teammate resume` 可随时恢复。"

    elif subcmd == "resume":
        state.resume()
        state.save(settings)
        return "▶️ 已恢复全天候队友的主动巡检与预警推送。"

    elif subcmd == "mute":
        if len(parts) < 2:
            return "用法：`/teammate mute <source>`（例如：`/teammate mute disk`、`/teammate mute cpu`）"
        source = parts[1].lower()
        changed = state.mute(source)
        if changed is None:
            return unknown_source_text(source)
        shown = _shown_source(source)
        if changed:
            state.save(settings)
            return f"🔇 已静音告警源 `{shown}`。后续将不再主动推送该项预警。"
        return f"ℹ️ 告警源 `{shown}` 已处于静音列表中。"

    elif subcmd == "unmute":
        if len(parts) < 2:
            return "用法：`/teammate unmute <source>`"
        source = parts[1].lower()
        changed = state.unmute(source)
        if changed is None:
            return unknown_source_text(source)
        shown = _shown_source(source)
        if changed:
            state.save(settings)
            return f"🔔 已取消静音告警源 `{shown}`。"
        return f"⚠️ 告警源 `{shown}` 不在静音列表中。"

    else:
        return f"未知子命令 `{subcmd}`。支持：`/teammate status`、`/teammate check`、`/teammate pulse`、`/teammate pause`、`/teammate resume`、`/teammate mute`。"


# -----------------------------------------------------------------------------
# Personal Tool Adapters
# -----------------------------------------------------------------------------

async def teammate_status_tool(settings: Settings, _arg: str, **_kwargs: Any) -> ToolResult:
    """Check Always-On Teammate sentry status."""
    return ToolResult(ok=True, text=teammate_status_text(settings))


async def teammate_check_tool(settings: Settings, _arg: str, **_kwargs: Any) -> ToolResult:
    """Run immediate proactive sentry patrol."""
    return ToolResult(ok=True, text=await asyncio.to_thread(run_teammate_command, settings, "check"))


async def teammate_pulse_tool(settings: Settings, arg: str, **_kwargs: Any) -> ToolResult:
    """Generate teammate daily morning/evening pulse."""
    mode = arg.strip().lower() if arg.strip() else "auto"
    text = await asyncio.to_thread(teammate_daily_pulse, settings, mode=mode)
    return ToolResult(ok=True, text=text)


async def teammate_pause_tool(settings: Settings, arg: str, **_kwargs: Any) -> ToolResult:
    """Pause sentry alerts for a given number of hours."""
    return ToolResult(ok=True, text=run_teammate_command(settings, f"pause {arg}".strip()))


async def teammate_resume_tool(settings: Settings, _arg: str, **_kwargs: Any) -> ToolResult:
    """Resume sentry alerts."""
    return ToolResult(ok=True, text=run_teammate_command(settings, "resume"))


async def teammate_run_tool(settings: Settings, arg: str, **_kwargs: Any) -> ToolResult:
    """Execute generic teammate subcommand."""
    return ToolResult(ok=True, text=await asyncio.to_thread(run_teammate_command, settings, arg))


TOOLS = (
    PersonalTool("teammate", "全天候智能体队友综合控制 (/teammate [check|pause|resume|mute])", DangerLevel.WRITE_SAFE, teammate_run_tool,
                 keywords=("队友", "teammate", "哨兵", "sentry")),
    PersonalTool("teammate.status", "查看全天候智能体队友状态与配置", DangerLevel.READ, teammate_status_tool,
                 keywords=("队友状态", "哨兵状态", "巡检状态")),
    PersonalTool("teammate.check", "立即执行全系统与项目健康巡检", DangerLevel.READ, teammate_check_tool,
                 keywords=("系统巡检", "立刻巡检", "排查", "体检", "patrol")),
    PersonalTool("teammate.pause", "暂停全天候队友的主动预警推送", DangerLevel.WRITE_SAFE, teammate_pause_tool,
                 keywords=("暂停巡检", "暂停预警", "暂停提醒")),
    PersonalTool("teammate.resume", "恢复全天候队友的主动巡检与预警推送", DangerLevel.WRITE_SAFE, teammate_resume_tool,
                 keywords=("恢复巡检", "恢复预警", "恢复提醒")),
    PersonalTool(
        "teammate.pulse",
        "智能体队友晨会早报与晚间总结 (/teammate pulse [morning|evening])",
        DangerLevel.READ,
        teammate_pulse_tool,
        keywords=("今日早报", "今日晚报", "队友简报", "每日脉搏", "pulse"),
    ),
)
