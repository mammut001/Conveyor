"""CLI presence, auth probing, and model-list parsing."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger("conveyor.workers")


CMD_AUTH_FAIL_PATTERN = re.compile(
    r"401|Authentication failed|not logged",
    re.IGNORECASE,
)
AGY_AUTH_FAIL_PATTERN = re.compile(
    r"not logged in|login|authenticate|unauthorized|401",
    re.IGNORECASE,
)


def _is_agy_error_line(line: str) -> bool:
    lower = line.strip().lower()
    if not lower:
        return True
    return "error" in lower or bool(AGY_AUTH_FAIL_PATTERN.search(lower))


def _find_binary(worker_def: dict[str, Any]) -> str | None:
    bin_name = worker_def["bin"]
    if worker_def["id"] == "pi":
        # CONVEYOR_PI_BIN > vendored binary > PATH (settings.pi_bin is not
        # reachable from detection, which is cached process-wide).
        from conveyor.core.pi_binary import resolve_pi_bin
        resolved = resolve_pi_bin(None)
        if os.path.sep in resolved:
            return resolved if Path(resolved).expanduser().is_file() else None
        return shutil.which(resolved)
    return shutil.which(bin_name)


def detect_worker(worker_def: dict[str, Any]) -> dict[str, Any]:
    bin_name = worker_def["bin"]
    which_path = _find_binary(worker_def)
    if not which_path:
        return {
            "installed": False,
            "version": None,
            "path": None,
            "auth": "unknown",
        }

    installed = True
    path = which_path
    version: str | None = None
    try:
        proc = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout:
            first_line = proc.stdout.strip().splitlines()[0].strip()
            version = first_line or None
    except Exception as exc:
        logger.debug("Failed checking version for %s: %s", bin_name, exc)
        version = None

    auth_type = worker_def.get("auth_type", "none")
    auth = "unknown"
    if auth_type == "cmd":
        auth_cmd = [path] + worker_def["auth_command"][1:]
        wid = worker_def["id"]
        try:
            proc = subprocess.run(
                auth_cmd,
                capture_output=True,
                text=True,
                timeout=20,
            )
            output = (proc.stdout or "") + " " + (proc.stderr or "")
            if wid == "agy":
                if proc.returncode == 0:
                    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
                    has_valid_line = any(not _is_agy_error_line(line) for line in lines)
                    auth = "ok" if has_valid_line else "unknown"
                else:
                    if AGY_AUTH_FAIL_PATTERN.search(output):
                        auth = "needs_login"
                    else:
                        auth = "unknown"
            elif wid == "cmd":
                if proc.returncode != 0 or CMD_AUTH_FAIL_PATTERN.search(output):
                    auth = "needs_login"
                else:
                    auth = "ok"
            elif wid == "grok":
                auth_file = Path(os.path.expanduser("~")) / ".grok" / "auth.json"
                if auth_file.is_file() and proc.returncode == 0:
                    auth = "ok"
                else:
                    auth = "needs_login"
            else:
                auth = "ok" if proc.returncode == 0 else "needs_login"
        except subprocess.TimeoutExpired:
            logger.debug("Auth check timed out for %s", bin_name)
            auth = "unknown" if wid == "agy" else "needs_login"
        except Exception as exc:
            logger.debug("Failed checking auth for %s: %s", bin_name, exc)
            auth = "unknown" if wid == "agy" else "needs_login"

    return {
        "installed": installed,
        "version": version,
        "path": path,
        "auth": auth,
    }


def parse_agy_models(text: str) -> list[dict[str, str]]:
    models: list[dict[str, str]] = []
    seen = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            parts = line.split("\t", 1)
            mid = parts[0].strip()
            label = parts[1].strip() or mid
        else:
            parts = re.split(r"\s{2,}|\s+", line, maxsplit=1)
            mid = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else mid
        if mid and mid not in seen:
            seen.add(mid)
            models.append({"id": mid, "label": label})
    return models


_CMD_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:-]*$")
_CMD_MODEL_STOP_RE = re.compile(r"^(Pass the full id|Docs:|Decision models)", re.IGNORECASE)


def parse_cmd_models(text: str) -> list[dict[str, str]]:
    """Keep only real "<vendor>/<model>   <description>" rows of `cmd --list-models`.

    Help and footer text ("Pass the full id ...", "cmd --model ...", "Docs: ...")
    and the headless "Decision models" section are not selectable models.
    """
    models: list[dict[str, str]] = []
    seen = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _CMD_MODEL_STOP_RE.match(line):
            break
        parts = re.split(r"\s{2,}|\t", line, maxsplit=1)
        mid = parts[0].strip()
        if not _CMD_MODEL_ID_RE.fullmatch(mid):
            continue
        desc = parts[1].strip() if len(parts) > 1 else mid
        if mid not in seen:
            seen.add(mid)
            models.append({"id": mid, "label": desc or mid})
    return models
