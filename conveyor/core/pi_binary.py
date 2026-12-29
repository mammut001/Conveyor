"""Which Pi binary to run."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]


def vendored_pi_bin() -> Path:
    """Path of the Pi binary installed by scripts/install_pi.sh (may not exist)."""
    return _REPO_ROOT / "vendor" / "pi" / "node_modules" / ".bin" / "pi"


def resolve_pi_bin(settings: Any) -> str:
    """CONVEYOR_PI_BIN > settings.pi_bin > vendored binary > `pi` on PATH."""
    explicit = str(os.getenv("CONVEYOR_PI_BIN") or getattr(settings, "pi_bin", "") or "").strip()
    if explicit:
        return explicit
    vendored = vendored_pi_bin()
    if vendored.is_file():
        return str(vendored)
    return "pi"
