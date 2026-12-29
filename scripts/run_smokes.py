#!/usr/bin/env python3
"""Run smoke scripts sequentially or in parallel with isolated temp roots.

Each script gets its own TMPDIR, CODEX_WORKSPACE_ROOT, CODEX_TASK_ROOT, and
CODEX_MEMORY_ROOT subdirectories. Output is captured per script and printed as
one block with its ``>>> script`` header and duration. No new scripts are
started after the first failure, and the exit status is non-zero if any script
fails.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CODEX_ROOT_SUBDIRS = (
    ("CODEX_WORKSPACE_ROOT", "workspace"),
    ("CODEX_TASK_ROOT", "tasks"),
    ("CODEX_MEMORY_ROOT", "memory"),
)


def _slug(script: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", Path(script).stem) or "smoke"


def _run_one(
    index: int,
    script: str,
    run_dir: Path,
    base_env: dict[str, str],
) -> tuple[str, int, float, str]:
    script_dir = run_dir / f"{index:03d}-{_slug(script)}"
    tmp_dir = script_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = dict(base_env)
    env["TMPDIR"] = str(tmp_dir)
    for env_name, sub in CODEX_ROOT_SUBDIRS:
        target = script_dir / sub
        target.mkdir(parents=True, exist_ok=True)
        env[env_name] = str(target)

    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, script],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        env=env,
    )
    elapsed = time.monotonic() - started
    return script, proc.returncode, elapsed, proc.stdout


def _print_result(script: str, returncode: int, elapsed: float, output: str) -> None:
    block = f">>> {script} ({elapsed:.2f}s)\n{output}"
    if output and not output.endswith("\n"):
        block += "\n"
    if returncode != 0:
        block += f"FAILED: {script} exited with {returncode}\n"
    sys.stdout.write(block)
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--jobs", type=int, default=1, help="Number of smoke scripts to run at once")
    parser.add_argument("scripts", nargs="*", help="Smoke script paths to run")
    args = parser.parse_args(argv)

    jobs = max(1, args.jobs)
    if not args.scripts:
        return 0

    base_env = dict(os.environ)
    run_dir = Path(tempfile.mkdtemp(prefix="conveyor-smokes-", dir=base_env.get("TMPDIR") or None))
    failed_rc = 0
    try:
        pending = iter(enumerate(args.scripts))
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            in_flight: set[concurrent.futures.Future[tuple[str, int, float, str]]] = set()

            def submit_next() -> bool:
                if failed_rc != 0:
                    return False
                try:
                    index, script = next(pending)
                except StopIteration:
                    return False
                in_flight.add(pool.submit(_run_one, index, script, run_dir, base_env))
                return True

            for _ in range(jobs):
                if not submit_next():
                    break

            while in_flight:
                done, in_flight = concurrent.futures.wait(
                    in_flight,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for future in done:
                    script, rc, elapsed, output = future.result()
                    _print_result(script, rc, elapsed, output)
                    if rc != 0 and failed_rc == 0:
                        failed_rc = rc
                while len(in_flight) < jobs and submit_next():
                    pass
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    return failed_rc


if __name__ == "__main__":
    raise SystemExit(main())
