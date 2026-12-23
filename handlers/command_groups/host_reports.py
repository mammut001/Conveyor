"""Diagnostics, audits and health report handlers."""
from __future__ import annotations

import asyncio
import json

from conveyor.core.redaction import truncate
from scripts.auto_maintain import run_maintenance
from scripts.diagnostics import diagnostics_report
from scripts.doctor import (
    check_disk,
    check_latest_job,
    check_runtime_dirs,
    check_workspace,
)
from scripts.harness_common import check_provider_models, check_systemd_active
from scripts.job_audit import run_job_audit
from scripts.log_summary import summarize_log
from scripts.metadata_report import metadata_report
from scripts.metrics_report import metrics_report
from scripts.rate_limit_report import rate_limit_report
from scripts.security_audit import run_security_audit
from scripts.smoke import run_smoke
from scripts.edit_harness import run_edit_harness
from scripts.health_snapshot import health_snapshot

from .base import _int_arg, _join_arg

async def _maintain(msg, port, _runner, settings, arg):
    keep = _int_arg(arg, default=50, lo=1, hi=500)
    try:
        outcome = await run_maintenance(".env", "conveyor-telegram-bot", clean_threshold=100, keep=keep)
    except Exception as exc:
        await port.reply(msg, f"maintain 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, outcome.summary)


def _doctor_report(settings) -> str:
    results = [
        check_systemd_active("conveyor-telegram-bot"),
        check_workspace(settings),
        check_provider_models(settings),
        check_disk(settings.codex_task_root),
    ]
    results.extend(check_runtime_dirs(settings))
    results.extend(check_latest_job(settings))
    return "\n".join(r.line() for r in results)


async def _doctor(msg, port, _runner, settings, _arg):
    # Shells out to systemctl and walks runtime dirs. Keep the loop free.
    text = await asyncio.to_thread(_doctor_report, settings)
    await port.reply(msg, text)


async def _diag(msg, port, _runner, _settings, arg):
    since = _join_arg(arg) or "1 hour ago"
    try:
        text = await asyncio.to_thread(
            diagnostics_report, ".env", "conveyor-telegram-bot", since, metrics_limit=20,
        )
    except Exception as exc:
        await port.reply(msg, f"diag 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, text)


async def _security(msg, port, _runner, _settings, arg):
    since = _join_arg(arg) or "1 hour ago"
    try:
        results = await asyncio.to_thread(
            run_security_audit, ".env", "conveyor-telegram-bot", since,
        )
    except Exception as exc:
        await port.reply(msg, f"security 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, "\n".join(r.line() for r in results))


async def _ratelimit(msg, port, _runner, _settings, arg):
    limit = _int_arg(arg, default=5, lo=1, hi=20)
    await port.reply(msg, await asyncio.to_thread(rate_limit_report, ".env", limit))


async def _audit(msg, port, _runner, _settings, arg):
    stale = _int_arg(arg, default=90, lo=1, hi=24 * 60)
    try:
        results = await asyncio.to_thread(run_job_audit, ".env", stale)
    except Exception as exc:
        await port.reply(msg, f"audit 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, "\n".join(r.line() for r in results))


async def _log(msg, port, _runner, _settings, arg):
    selector = _join_arg(arg) or "latest"
    try:
        text = await asyncio.to_thread(summarize_log, ".env", selector, limit=12)
    except Exception as exc:
        await port.reply(msg, f"log 没读成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, text)


async def _meta(msg, port, _runner, _settings, arg):
    selector = _join_arg(arg) or "latest"
    try:
        text = await asyncio.to_thread(metadata_report, ".env", selector)
    except Exception as exc:
        await port.reply(msg, f"meta 没读成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, text)


async def _metrics(msg, port, _runner, _settings, arg):
    limit = _int_arg(arg, default=20, lo=1, hi=100)
    await port.reply(msg, await asyncio.to_thread(metrics_report, ".env", limit))


def _health_summary(snapshot: dict) -> str:
    latest = snapshot.get("latest_job") if isinstance(snapshot.get("latest_job"), dict) else {}
    metrics = snapshot.get("metrics") if isinstance(snapshot.get("metrics"), dict) else {}
    checks = snapshot.get("checks") if isinstance(snapshot.get("checks"), dict) else {}
    offline = checks.get("offline_harnesses", [])
    offline_status = " ".join(
        f"{item.get('name')}={'ok' if item.get('ok') else 'fail'}"
        for item in offline
        if isinstance(item, dict)
    ) or "none"
    triage = snapshot.get("triage") if isinstance(snapshot.get("triage"), list) else []
    failed_checks = [
        item
        for group in checks.values()
        if isinstance(group, list)
        for item in group
        if isinstance(item, dict) and not item.get("ok")
    ]
    if not snapshot.get("ok"):
        lines = ["Health: failed"]
        if failed_checks:
            lines.append("Failing checks:")
            lines.extend(f"- {item.get('name', 'check')}: {item.get('detail', '')}" for item in failed_checks[:6])
        if triage:
            lines.append("Triage:")
            lines.extend(str(item) for item in triage[:4])
        else:
            lines.append("Triage: Run /diag for details.")
        lines.append(
            f"Recent: jobs={metrics.get('count', 0)} success={metrics.get('success_rate', 0)}%"
            f" rate_limits={metrics.get('rate_limit_hits', 0)}"
        )
        return "\n".join(lines)

    lines = [
        f"Health: {'ok' if snapshot.get('ok') else 'failed'}",
        f"Latest: {latest.get('id', '(none)')} · {latest.get('state', 'unknown')} · {latest.get('summary', '')}",
        f"Recent: jobs={metrics.get('count', 0)} success={metrics.get('success_rate', 0)}%"
        f" rate_limits={metrics.get('rate_limit_hits', 0)}",
        f"Offline: {offline_status}",
    ]
    if triage:
        lines.append("Triage:")
        lines.extend(str(item) for item in triage[:4])
    else:
        lines.append("Triage: No failing checks.")
    return "\n".join(lines)


async def _health(msg, port, _runner, _settings, arg):
    raw = arg.lower().split()
    compact_json = "json" in raw
    full = "full" in raw
    try:
        snapshot = await asyncio.to_thread(
            health_snapshot,
            ".env",
            "conveyor-telegram-bot",
            "1 hour ago",
            metrics_limit=20,
            include_security=full and "nosecurity" not in raw,
            include_offline=full,
        )
    except Exception as exc:
        await port.reply(msg, f"health 没跑成：{truncate(str(exc), 1200)}")
        return
    if compact_json:
        await port.reply(msg, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")))
        return
    await port.reply(msg, _health_summary(snapshot))


async def _smoke(msg, port, _runner, _settings, _arg):
    await port.reply(msg, "开始 smoke。它会跑一条最小 Codex 端到端测试。")
    try:
        code = await run_smoke(".env", "conveyor-telegram-bot", notify=False)
    except Exception as exc:
        await port.reply(msg, f"smoke 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, "smoke 通过。" if code == 0 else "smoke 失败，发 /doctor 看细节。")


async def _editcheck(msg, port, _runner, _settings, _arg):
    await port.reply(msg, "开始 editcheck。它会建临时 repo，让 Codex 真改一个文件，然后自动验收和清理。")
    try:
        outcome = await run_edit_harness(".env", notify=False)
    except Exception as exc:
        await port.reply(msg, f"editcheck 没跑成：{truncate(str(exc), 1200)}")
        return
    await port.reply(msg, outcome.summary)
