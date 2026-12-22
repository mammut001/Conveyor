"""personal_tools/sentry_checks.py — host and repository checks for the sentry."""
from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from conveyor.core.config import Settings
from personal_tools.sentry_state import SentryAlert

logger = logging.getLogger("conveyor.sentry")

# systemd unit states as printed by `systemctl is-active` / `systemctl show`.
# Values not listed here are shown as systemd printed them.
_UNIT_STATES = {
    "active": "运行中",
    "reloading": "正在重新加载",
    "inactive": "未运行",
    "failed": "已失败",
    "activating": "正在启动",
    "deactivating": "正在停止",
    "maintenance": "维护中",
    "unknown": "状态未知",
}
_UNIT_SUBSTATES = {
    "dead": "已停止",
    "exited": "已退出",
    "failed": "已失败",
    "auto-restart": "等待自动重启",
    "running": "运行中",
    "waiting": "等待触发",
}
_UNIT_RESULTS = {
    "exit-code": "进程异常退出",
    "signal": "进程被信号终止",
    "core-dump": "进程崩溃",
    "timeout": "启动或停止超时",
    "watchdog": "看门狗超时",
    "start-limit-hit": "重启次数过多，已停止重试",
    "resources": "系统资源不足",
    "oom-kill": "内存不足，进程被终止",
}


def _describe_unit_state(state: str, show_output: str) -> str:
    """Describe a systemd unit's state in Chinese, e.g. "已失败（进程异常退出）"."""
    props = {}
    for line in show_output.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()
    active = props.get("ActiveState") or state or "unknown"
    text = _UNIT_STATES.get(active, active)
    notes = []
    sub = _UNIT_SUBSTATES.get(props.get("SubState", ""))
    if sub and sub != text:
        notes.append(sub)
    result = props.get("Result", "")
    if result and result != "success":
        notes.append(_UNIT_RESULTS.get(result, result))
    return f"{text}（{'，'.join(notes)}）" if notes else text

# -----------------------------------------------------------------------------
# Sentry Checkers
# -----------------------------------------------------------------------------

def check_disk_space(settings: Settings) -> list[SentryAlert]:
    """Check disk usage on critical filesystem mount points."""
    alerts: list[SentryAlert] = []
    candidates = ["/", "/srv", "/home", str(settings.codex_workspace_root)]
    seen_devs: set[int] = set()

    for path_str in candidates:
        p = Path(path_str)
        if not p.exists():
            continue
        try:
            st = p.stat()
            dev = st.st_dev
            if dev in seen_devs:
                continue
            seen_devs.add(dev)

            usage = shutil.disk_usage(p)
            if usage.total < (1024 ** 3):
                # Skip dummy or pseudo-filesystems (e.g. macOS autofs /home)
                continue
            total_gb = usage.total / (1024 ** 3)
            free_gb = usage.free / (1024 ** 3)
            used_pct = ((usage.total - usage.free) / usage.total) * 100 if usage.total > 0 else 0

            threshold_pct = getattr(settings, "sentry_disk_threshold_pct", 90.0)
            threshold_gb = getattr(settings, "sentry_disk_threshold_gb", 3.0)

            if used_pct >= threshold_pct or free_gb <= threshold_gb:
                severity = "critical" if (free_gb < 1.0 or used_pct > 95.0) else "warning"
                summary = (
                    f"挂载路径 `{path_str}` 可用空间仅剩 {free_gb:.1f} GB ({100 - used_pct:.1f}% 可用，"
                    f"总空间 {total_gb:.1f} GB，已用 {used_pct:.1f}%)。"
                )
                alerts.append(
                    SentryAlert(
                        source="host.disk",
                        severity=severity,
                        title=f"磁盘空间偏低 ({path_str})",
                        summary=summary,
                        fingerprint=f"host.disk.{path_str}",
                        suggested_actions=[
                            {"label": "清理旧任务", "command": "/clean"},
                            {"label": "查看详细磁盘挂载情况", "command": "/disk"},
                        ],
                    )
                )
        except Exception as exc:
            logger.debug("Disk check failed on %s: %s", path_str, exc)
    return alerts


# Node.js renames its main thread, so ps shows every node process as
# "MainThread"; the program name comes from the command line instead.
_GENERIC_THREAD_NAMES = frozenset({
    "MainThread",
    # Firefox / Chromium name their child processes by role, not by program.
    "Isolated Web Co", "Isolated Servic", "Privileged Cont", "WebExtensions",
    "Web Content", "Utility Process", "RDD Process", "Socket Process", "GPU Process",
})
_LINUX_COMM_MAX = 15


def _program_name(pid: str) -> str:
    """Name of the program behind a pid (Linux), or "" when unavailable.

    /proc/<pid>/exe is the real binary but is only readable for our own
    processes; otherwise fall back to argv[0]. Firefox rewrites its command
    line into one space-separated string ("…/firefox -contentproc … 8 tab"),
    so a NUL-less command line contributes only its first word.
    """
    if not pid.isdigit():
        return ""
    proc = Path("/proc") / pid
    try:
        return os.path.basename(os.readlink(proc / "exe")).removesuffix(" (deleted)")
    except OSError:
        pass
    try:
        raw = (proc / "cmdline").read_bytes()
    except OSError:
        return ""
    text = raw.rstrip(b"\0")
    argv0 = text.split(b"\0", 1)[0].decode("utf-8", errors="replace").strip()
    if b"\0" not in text and " " in argv0:
        argv0 = argv0.split(" ", 1)[0]
    return os.path.basename(argv0)


def _sample_cpu_percent(pids: list[str], interval: float = 1.0) -> dict[str, float] | None:
    """CPU % per pid over the next `interval` seconds, from /proc/<pid>/stat (Linux).

    ps %CPU is the average over a process's whole lifetime, so a process that was
    busy days ago ranks high and a fresh spike barely shows. Returns None when
    /proc cannot be read, so the caller keeps ps's numbers.
    """
    def ticks() -> dict[str, int]:
        out: dict[str, int] = {}
        for pid in pids:
            try:
                raw = (Path("/proc") / pid / "stat").read_text()
            except OSError:
                continue
            fields = raw.rsplit(")", 1)[-1].split()
            try:
                out[pid] = int(fields[11]) + int(fields[12])  # utime + stime
            except (IndexError, ValueError):
                continue
        return out

    if not pids or not Path("/proc/self/stat").exists():
        return None
    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        return None
    before = ticks()
    if not before:
        return None
    time.sleep(interval)
    after = ticks()
    return {
        pid: max(0.0, (after[pid] - before[pid]) / hz / interval * 100.0)
        for pid in before
        if pid in after
    }


def _top_cpu_processes(limit: int = 3) -> list[tuple[str, str, float]]:
    """Return top (command, user, total_pcpu) groups using platform ps flags."""
    if limit <= 0:
        return []
    is_darwin = sys.platform == "darwin"
    cmd = (
        ["ps", "-Ao", "user,pcpu,pid,comm", "-r"]
        if is_darwin
        else ["ps", "-eo", "user:32,pcpu,pid,comm", "--sort=-pcpu", "--no-headers"]
    )
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return []
    if res.returncode != 0:
        return []

    lines = [line for line in (res.stdout or "").splitlines() if line.strip()]
    if is_darwin:
        lines = lines[1:]

    rows = [parts for parts in (line.strip().split(None, 3) for line in lines) if len(parts) == 4]
    # Linux: rank by what each process uses now, not its lifetime average.
    sampled = None if is_darwin else _sample_cpu_percent([parts[2] for parts in rows])

    totals: dict[tuple[str, str], float] = {}
    for user, pcpu_str, pid, comm in rows:
        try:
            pcpu = float(pcpu_str)
        except ValueError:
            continue
        if sampled is not None:
            pcpu = sampled.get(pid, 0.0)
        if not math.isfinite(pcpu):
            continue
        # macOS prints a full path; a Linux comm is a bare name and may contain "/" (kworker/…).
        comm = (os.path.basename(comm.strip()) if is_darwin else comm.strip()) or comm.strip()
        # Linux keeps only 15 characters of a process name ("Isolated Web Co" is a
        # Firefox content process, "chrome-headless" is chrome-headless-shell), and
        # Node.js renames its main thread; the command line has the real program.
        if comm in _GENERIC_THREAD_NAMES:
            comm = _program_name(pid) or comm
        elif not is_darwin and len(comm) == _LINUX_COMM_MAX:
            # Only take the untruncated form of the same name: for an interpreted
            # script ("networkd-dispat") the binary would just say "python3".
            full = _program_name(pid)
            if full.startswith(comm):
                comm = full
        # Linux cuts process titles to 15 chars, e.g. "next-server (v1": drop the version tail.
        comm = re.sub(r"\s*\(.*$", "", comm).strip()
        if not comm:
            continue
        key = (comm, user)
        totals[key] = totals.get(key, 0.0) + pcpu

    groups = [
        (comm, user, total)
        for (comm, user), total in totals.items()
        if total > 0
    ]
    groups.sort(key=lambda item: item[2], reverse=True)
    return groups[:limit]


def check_cpu_and_load(settings: Settings) -> list[SentryAlert]:
    """Check system load average and detect runaway processes."""
    alerts: list[SentryAlert] = []
    try:
        load1, load5, load15 = os.getloadavg()
    except (AttributeError, OSError):
        return alerts

    cpus = os.cpu_count() or 1
    load_ratio = load1 / cpus
    threshold_ratio = getattr(settings, "sentry_load_threshold_ratio", 2.0)

    # A CI job or a build pushes the 1-minute load over the line for a minute or
    # two and then it is gone. Only alert when the 5-minute load is high too.
    if load_ratio >= threshold_ratio and load5 / cpus >= threshold_ratio:
        summary = f"1分钟负载达到 {load1:.2f} ({cpus} 核 CPU，负载比例 {load_ratio:.1f}x)。"
        top_procs = _top_cpu_processes()
        if top_procs:
            items = "、".join(
                f"{comm}（{user}，{pcpu:.0f}%）"
                for comm, user, pcpu in top_procs
            )
            summary += f"占用最多：{items}。"
        alerts.append(
            SentryAlert(
                source="host.cpu",
                severity="warning",
                title="系统 CPU 负载过高",
                summary=summary,
                fingerprint=f"host.cpu.high_load",
                suggested_actions=[
                    {"label": "查看实时进程快照", "command": "/ps"},
                    {"label": "运行主机系统诊断", "command": "/diagnose"},
                ],
            )
        )
    return alerts


_TRANSIENT_STATES = ("activating", "deactivating", "reloading")
_RESTART_SETTLE_SECONDS = 5.0


def _is_passing_restart(unit: str, state: str, show_output: str) -> bool:
    """True when a unit was caught mid-restart (a deploy) and is running again.

    A unit waiting to be restarted after it crashed (SubState=auto-restart) is
    not passing: that is a crash loop and should alert.
    """
    if state not in _TRANSIENT_STATES or "SubState=auto-restart" in show_output:
        return False
    time.sleep(_RESTART_SETTLE_SECONDS)
    try:
        again = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    return again.stdout.strip() == "active"


def check_services(settings: Settings) -> list[SentryAlert]:
    """Check if monitored systemd services are active and healthy."""
    alerts: list[SentryAlert] = []
    monitored = getattr(settings, "sentry_monitored_services", ())
    if not monitored:
        return alerts

    # Quick check if systemctl exists
    if not shutil.which("systemctl"):
        return alerts

    for service in monitored:
        try:
            unit = service
            if not (unit.endswith(".service") or unit.endswith(".timer")):
                check_timer = subprocess.run(
                    ["systemctl", "is-active", f"{service}.timer"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if check_timer.stdout.strip() == "active":
                    unit = f"{service}.timer"

            res = subprocess.run(
                ["systemctl", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=5,
            )
            state = res.stdout.strip()
            if state != "active":
                # Check detailed substate / failure
                fail_res = subprocess.run(
                    ["systemctl", "show", unit, "--property=ActiveState,SubState,Result"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if _is_passing_restart(unit, state, fail_res.stdout if fail_res.returncode == 0 else ""):
                    continue
                details = _describe_unit_state(state, fail_res.stdout if fail_res.returncode == 0 else "")
                alias = "telegram" if "telegram" in unit else ("feishu" if "feishu" in unit else unit)
                alerts.append(
                    SentryAlert(
                        source="host.service",
                        severity="critical",
                        title=f"系统服务异常: {unit}",
                        summary=f"当前状态：{details}。",
                        fingerprint=f"host.service.{unit}",
                        suggested_actions=[
                            {"label": f"尝试重启服务", "command": f"/restart {alias}"},
                            {"label": f"查看最近服务日志", "command": f"/logs {unit}"},
                        ],
                    )
                )
        except Exception as exc:
            logger.debug("Service check failed on %s: %s", service, exc)
    return alerts


_SSH_SCANNER_MARKERS = (
    "[preauth]",
    "kex_exchange_identification",
    "Connection closed by",
    "Connection reset by peer",
    "invalid user",
    "send_error",
)
_JOURNAL_PREFIX_RE = re.compile(r"^\w{3} +\d+ [\d:]+ \S+ ")
_FIRST_LINE_SAMPLE_MAX = 160


def _is_ssh_scanner_noise(line: str) -> bool:
    """Return True if a journal line is routine internet SSH scanner noise."""
    if "sshd[" not in line and " sshd:" not in line:
        return False
    return any(marker in line for marker in _SSH_SCANNER_MARKERS)


def check_log_error_spikes(settings: Settings) -> list[SentryAlert]:
    """Detect sudden bursts of errors in host system journal."""
    alerts: list[SentryAlert] = []
    if not shutil.which("journalctl"):
        return alerts

    threshold = getattr(settings, "sentry_error_burst_threshold", 5)
    try:
        # Check errors in the last 10 minutes
        res = subprocess.run(
            ["journalctl", "-p", "err", "--since", "10 minutes ago", "-n", "200", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if res.returncode == 0 and res.stdout.strip():
            lines = [
                line
                for raw in res.stdout.splitlines()
                if (line := raw.strip())
                and not line.startswith("--")
                and not _is_ssh_scanner_noise(line)
            ]
            error_count = len(lines)
            if error_count >= threshold:
                latest_sample = _JOURNAL_PREFIX_RE.sub("", lines[-1]).strip()
                if len(latest_sample) > _FIRST_LINE_SAMPLE_MAX:
                    latest_sample = latest_sample[: _FIRST_LINE_SAMPLE_MAX - 1].rstrip() + "…"
                sample_errors = lines[-3:]
                summary = (
                    f"最近 10 分钟有 {error_count} 条错误日志，最新一条：{latest_sample}\n"
                    f"最新错误样例：\n• " + "\n• ".join(sample_errors)
                )
                alerts.append(
                    SentryAlert(
                        source="host.logs",
                        severity="warning",
                        title="日志错误突增预警",
                        summary=summary,
                        fingerprint="host.logs.error_burst",
                        suggested_actions=[
                            {"label": "查看最近服务日志", "command": "/logs"},
                            {"label": "运行深度系统诊断", "command": "/diagnose"},
                        ],
                    )
                )
    except Exception as exc:
        logger.debug("Log error check failed: %s", exc)
    return alerts


def check_repo_git(settings: Settings) -> list[SentryAlert]:
    """Check working repository status and flag abandoned dirty worktrees."""
    alerts: list[SentryAlert] = []
    ws = settings.codex_workspace_root
    if not ws.exists() or not (ws / ".git").exists():
        return alerts

    try:
        res = subprocess.run(
            ["git", "-C", str(ws), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            lines = [line for line in res.stdout.splitlines() if line.strip()]
            if len(lines) > 20:
                alerts.append(
                    SentryAlert(
                        source="repo.git",
                        severity="info",
                        title="工作区积累了较多未提交变更",
                        summary=f"主仓库 `{ws.name}` 当前有 {len(lines)} 个未提交或未跟踪文件。",
                        fingerprint=f"repo.git.{ws.name}.uncommitted",
                        suggested_actions=[
                            {"label": "查看工作区差异", "command": "/diff"},
                            {"label": "安全合入当前改动", "command": "/apply"},
                        ],
                    )
                )
    except Exception as exc:
        logger.debug("Git status check failed: %s", exc)
    return alerts


def check_github_ci(settings: Settings) -> list[SentryAlert]:
    """Check if the latest GitHub Actions CI run on the default branch failed (when configured)."""
    alerts: list[SentryAlert] = []
    token = getattr(settings, "github_token", None)
    repo = getattr(settings, "github_default_repo", None)
    if not token or not repo:
        return alerts

    try:
        from personal_tools.github_tools import github_ci_counts

        res = github_ci_counts(settings, "")
        if res is None:
            return alerts
        ref, counts = res
        failure = counts.get("failure", 0)
        pending = counts.get("pending", 0)
        total = counts.get("total", 0)
        if failure > 0 and pending == 0:
            alerts.append(
                SentryAlert(
                    source="repo.ci",
                    severity="critical",
                    title="自动构建没有通过",
                    summary=f"仓库「{repo}」{ref} 分支最新一次自动构建失败（{failure}/{total} 项检查失败）。",
                    fingerprint=f"repo.ci.{repo}.failure",
                    suggested_actions=[
                        {"label": "查看构建状态", "command": "/github_ci"},
                        {"label": "启动自动排查与修复", "command": "/fix 排查并修复默认分支的构建失败"},
                    ],
                )
            )
    except Exception as exc:
        logger.warning("GitHub CI check failed: %s", exc)
    return alerts
