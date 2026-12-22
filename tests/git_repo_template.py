"""Cache initial git repos per process so test fixtures copy instead of running git."""
from __future__ import annotations

import atexit
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

_LOCK = threading.Lock()
_CACHE_DIR: Path | None = None
_TEMPLATES: dict[tuple[tuple[tuple[str, str], ...], str], tuple[Path, str]] = {}


def _ensure_cache_dir() -> Path:
    global _CACHE_DIR
    if _CACHE_DIR is None:
        cache_dir = Path(tempfile.mkdtemp(prefix="conveyor-git-template-"))
        atexit.register(shutil.rmtree, cache_dir, True)
        _CACHE_DIR = cache_dir
    return _CACHE_DIR


def _build_template(files_key: tuple[tuple[str, str], ...], message: str) -> tuple[Path, str]:
    cache_dir = _ensure_cache_dir()
    template_dir = cache_dir / f"repo-{len(_TEMPLATES)}"
    template_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(template_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(template_dir), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(template_dir), "config", "user.name", "Supervisor Test"],
        check=True,
        capture_output=True,
    )
    for rel_path, content in files_key:
        file_path = template_dir / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(template_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(template_dir), "commit", "-qm", message], check=True, capture_output=True)
    head = subprocess.run(
        ["git", "-C", str(template_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return template_dir, head


def init_repo(repo_dir: Path, files: Mapping[str, str], message: str = "initial commit") -> str:
    """Copy a cached git repo containing ``files`` into ``repo_dir`` and return HEAD."""
    files_key = tuple(sorted(files.items()))
    key = (files_key, message)
    with _LOCK:
        entry = _TEMPLATES.get(key)
        if entry is None:
            entry = _build_template(files_key, message)
            _TEMPLATES[key] = entry
        template_dir, head = entry
    shutil.copytree(template_dir, repo_dir, symlinks=True)
    return head
