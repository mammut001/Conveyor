#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conveyor.core.config import load_settings
from scripts.harness_common import (
    CheckResult,
    attempt_completed,
    check_chat_provider,
    check_pi_backend,
    check_provider_models,
    check_systemd_active,
    latest_attempt_file,
    latest_final_file,
    print_results,
)
from scripts.job_metadata import job_sort_time, load_job_metadata, metadata_text
from scripts.telegram_api import send_message


def check_workspace(settings) -> CheckResult:
    root = settings.codex_workspace_root
    if not root.exists():
        return CheckResult("workspace", False, f"{root} missing")
    git_dir = root / ".git"
    return CheckResult("workspace", git_dir.exists(), f"{root} git={'yes' if git_dir.exists() else 'no'}")


def check_runtime_dirs(settings) -> list[CheckResult]:
    results: list[CheckResult] = []
    for name, path in [
        ("task root", settings.codex_task_root),
        ("logs", settings.codex_task_root / "logs"),
        ("worktrees", settings.codex_task_root / "worktrees"),
    ]:
        results.append(CheckResult(name, path.exists(), str(path)))

    logs_root = settings.codex_task_root / "logs"
    worktrees_root = settings.codex_task_root / "worktrees"
    log_count = len([path for path in logs_root.iterdir() if path.is_dir()]) if logs_root.exists() else 0
    worktree_count = len([path for path in worktrees_root.iterdir() if path.is_dir()]) if worktrees_root.exists() else 0
    log_detail = f"{log_count} job log dirs"
    worktree_detail = f"{worktree_count} worktrees"
    if log_count >= 100:
        log_detail += "; consider scripts/lifecycle.py clean --keep 50"
    if worktree_count >= 100:
        worktree_detail += "; consider scripts/lifecycle.py clean --keep 50"
    results.append(CheckResult("log count", log_count < 200, log_detail))
    results.append(CheckResult("worktree count", worktree_count < 200, worktree_detail))
    return results


_UNFINISHED_JOB_STATES = frozenset({"cancelled", "running", "queued", "interrupted"})
# Same 90-minute threshold as scripts/job_audit.py --stale-minutes.
_STALE_RUNNING_SECONDS = 90 * 60


def _stale_running_jobs(candidates: list[Path]) -> list[str]:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=_STALE_RUNNING_SECONDS)
    stale: list[tuple[datetime, str]] = []
    for job_dir in candidates:
        metadata = load_job_metadata(job_dir)
        state = metadata_text(metadata, "state").strip().lower() if metadata else ""
        if state != "running":
            continue
        started = job_sort_time(job_dir)
        if started <= cutoff:
            stale.append((started, job_dir.name))
    return [name for _started, name in sorted(stale)]


def _latest_finished_job_dir(candidates: list[Path]) -> Path | None:
    for job_dir in sorted(candidates, key=job_sort_time, reverse=True):
        metadata = load_job_metadata(job_dir)
        state = metadata_text(metadata, "state").strip().lower() if metadata else ""
        if state in _UNFINISHED_JOB_STATES:
            continue
        return job_dir
    return None


def check_latest_job(settings) -> list[CheckResult]:
    logs_root = settings.codex_task_root / "logs"
    candidates = [path for path in logs_root.iterdir() if path.is_dir()] if logs_root.exists() else []
    if not candidates:
        return [CheckResult("latest job", False, "no logs found")]

    stale_running = _stale_running_jobs(candidates)
    stale_checks = [CheckResult("stale running job", False, ", ".join(stale_running))] if stale_running else []

    job_dir = _latest_finished_job_dir(candidates)
    if not job_dir:
        return [CheckResult("latest job", True, "no finished job to check"), *stale_checks]

    results = [CheckResult("latest job", True, str(job_dir)), *stale_checks]
    attempt = latest_attempt_file(job_dir)
    final = latest_final_file(job_dir)
    if attempt:
        results.append(CheckResult("latest attempt", True, str(attempt)))
        completed = attempt_completed(attempt)
        results.append(CheckResult("latest completed", completed, "completion event present" if completed else "completion event missing"))
    else:
        results.append(CheckResult("latest attempt", False, "missing attempt-*.jsonl"))

    if final and final.exists():
        preview = final.read_text(encoding="utf-8", errors="replace").strip().replace("\n", " ")[:180]
        results.append(CheckResult("latest final", bool(preview), preview or "empty"))
    else:
        results.append(CheckResult("latest final", False, "missing final file"))
    return results


def check_disk(path: Path) -> CheckResult:
    usage = shutil.disk_usage(path)
    free_pct = usage.free / usage.total if usage.total else 0
    detail = f"free={usage.free // (1024**3)}GiB total={usage.total // (1024**3)}GiB"
    return CheckResult("disk", free_pct > 0.10, detail)


def main() -> None:
    parser = argparse.ArgumentParser(description="Show operational health for the Telegram Codex runner.")
    parser.add_argument("--env", default=".env", help="Path to .env file")
    parser.add_argument("--service", default="conveyor-telegram-bot", help="systemd service name")
    parser.add_argument("--send-test", action="store_true", help="Send a Telegram Bot API test message")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = parser.parse_args()

    settings = load_settings(args.env)
    results: list[CheckResult] = [
        check_systemd_active(args.service),
        check_workspace(settings),
        check_provider_models(settings),
        check_disk(settings.codex_task_root),
    ]
    results.extend(check_runtime_dirs(settings))
    results.extend(check_latest_job(settings))

    results.extend(check_pi_backend(settings))
    chat_result = check_chat_provider(settings)
    if chat_result is not None:
        results.append(chat_result)

    if args.send_test:
        try:
            send_message(settings, "Doctor harness Telegram send test.")
            results.append(CheckResult("telegram", True, "sendMessage ok"))
        except Exception as exc:
            results.append(CheckResult("telegram", False, f"sendMessage failed: {exc}"))

    if args.json:
        print(
            json.dumps(
                {
                    "ok": all(result.ok for result in results),
                    "checks": [
                        {
                            "name": result.name,
                            "ok": result.ok,
                            "detail": result.detail,
                        }
                        for result in results
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        raise SystemExit(0 if all(result.ok for result in results) else 1)

    ok = print_results(results)
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
