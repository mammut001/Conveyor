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
_TEMPLATES: dict[tuple[tuple[tuple[str, str], ...], str, str, str], tuple[Path, str]] = {}


def _ensure_cache_dir() -> Path:
    global _CACHE_DIR
    if _CACHE_DIR is None:
        cache_dir = Path(tempfile.mkdtemp(prefix="conveyor-git-template-"))
        atexit.register(shutil.rmtree, cache_dir, True)
        _CACHE_DIR = cache_dir
    return _CACHE_DIR


def _build_template(
    files_key: tuple[tuple[str, str], ...],
    message: str,
    user_name: str,
    user_email: str,
) -> tuple[Path, str]:
    cache_dir = _ensure_cache_dir()
    template_dir = cache_dir / f"repo-{len(_TEMPLATES)}"
    template_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(template_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(template_dir), "config", "user.email", user_email],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(template_dir), "config", "user.name", user_name],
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


def init_repo(
    repo_dir: Path,
    files: Mapping[str, str],
    message: str = "initial commit",
    user_name: str = "Supervisor Test",
    user_email: str = "test@example.com",
) -> str:
    """Copy a cached git repo containing ``files`` into ``repo_dir`` and return HEAD."""
    files_key = tuple(sorted(files.items()))
    key = (files_key, message, user_name, user_email)
    with _LOCK:
        entry = _TEMPLATES.get(key)
        if entry is None:
            entry = _build_template(files_key, message, user_name, user_email)
            _TEMPLATES[key] = entry
        template_dir, head = entry
    dirs_exist_ok = False
    if repo_dir.exists():
        if not repo_dir.is_dir() or any(repo_dir.iterdir()):
            raise FileExistsError(f"destination already exists and is not empty: {repo_dir}")
        dirs_exist_ok = True
    shutil.copytree(template_dir, repo_dir, symlinks=True, dirs_exist_ok=dirs_exist_ok)
    return head
