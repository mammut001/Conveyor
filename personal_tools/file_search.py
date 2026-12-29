"""personal_tools/file_search.py — File Search for Conveyor (P4.2 / P4.2.1).

Natural-language-first file search with strict safety boundaries.
Only allows searching under configured roots, rejects secrets/sensitive files.
All output passes redact_text + truncate.

Internal functions return structured results with absolute paths for
safe reading; display paths are for user-facing output only.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG

from conveyor.core.config import Settings
from personal_tools.base import ToolResult
from conveyor.core.redaction import redact_text, truncate

logger = logging.getLogger(__name__)

# Blocked patterns (relative to root)
_BLOCKED_PATTERNS = (
    ".env",
    "secrets/",
    ".ssh/",
    "private",
    "token",
    "google_token.json",
    "client_secret.json",
    "credentials.json",
    ".pem",
    ".key",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    ".npmrc",
    ".netrc",
    ".git/",
)

# Installed or generated files, not the user's own
_SKIPPED_FOLDERS = frozenset({".git", "node_modules", "site-packages", "__pycache__"})

# Binary file extensions to skip
_BINARY_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin",
    ".mp3", ".mp4", ".avi", ".mov", ".wav",
    ".sqlite", ".db",
})


def _get_allowed_roots(settings: Settings) -> list[Path]:
    """Get list of allowed search roots."""
    roots = []
    
    # Always include workspace root
    roots.append(settings.codex_workspace_root)
    
    # Include memory root (notes)
    roots.append(settings.codex_memory_root / "notes")
    
    # Include KB root if configured
    kb_root = settings.kb_root or str(settings.codex_memory_root / "kb")
    roots.append(Path(kb_root).expanduser())
    
    # Include additional allowed roots if configured
    if settings.file_search_allowed_roots:
        for root_str in settings.file_search_allowed_roots.split(","):
            root_str = root_str.strip()
            if root_str:
                roots.append(Path(root_str).expanduser().resolve())
    
    return roots


def _paths_below_roots(path: Path, allowed_roots: list[Path]) -> list[str]:
    """The path below each allowed root that holds it. A link counts as the file it leads to."""
    try:
        target = path.resolve()
        roots = [root.resolve() for root in allowed_roots]
    except (OSError, RuntimeError, ValueError):  # links that lead in a circle, or a name that cannot be
        return []
    return [str(target.relative_to(root)) for root in roots if target.is_relative_to(root)]


def _is_path_allowed(path: Path, allowed_roots: list[Path]) -> bool:
    """Check if path is under any allowed root."""
    return bool(_paths_below_roots(path, allowed_roots))


def _is_blocked_pattern(path_str: str) -> bool:
    """Check if path matches any blocked pattern."""
    name = path_str.casefold()  # not lower(): macOS also opens "secrets" as "ſecrets"
    for pattern in _BLOCKED_PATTERNS:
        if pattern in name:
            return True
    return False


def may_read(settings: Settings, path: Path) -> bool:
    """Under an allowed root and not a secret there: neither the name asked for nor the file it leads to."""
    allowed_roots = _get_allowed_roots(settings)
    below = _paths_below_roots(path, allowed_roots)
    if not below or all(map(_is_blocked_pattern, below)):
        return False
    asked = Path(os.path.abspath(path))
    roots = [*allowed_roots, *(root.resolve() for root in allowed_roots)]
    names = [str(asked.relative_to(root)) for root in roots if asked.is_relative_to(root)]
    return not names or not all(map(_is_blocked_pattern, names))


def _is_binary_file(path: Path) -> bool:
    """Check if file has a binary extension."""
    return path.suffix.lower() in _BINARY_EXTENSIONS


def _is_too_large(path: Path, max_bytes: int) -> bool:
    """Check if file exceeds max size."""
    try:
        return path.stat().st_size > max_bytes
    except OSError:
        return True


def list_roots(settings: Settings) -> ToolResult:
    """List configured search roots."""
    roots = _get_allowed_roots(settings)
    lines = ["允许的搜索根目录:"]
    for root in roots:
        exists = root.exists()
        status = "✓" if exists else "✗"
        lines.append(f"  {status} {root}")
    return ToolResult(ok=True, text="\n".join(lines))


def searchable_files(settings: Settings) -> Iterator[tuple[Path, Path, str]]:
    """Every file that files.search and the knowledge base may look into, once.

    Gives its root, the file, and its path below the root. Links are left out: what they lead to
    has a name of its own, if it may be found at all.
    """
    allowed_roots = _get_allowed_roots(settings)
    extensions = set(settings.file_search_extensions.split(","))
    seen: set[tuple[int, int]] = set()
    for root in allowed_roots:
        for folder, folders, names in os.walk(root):
            # Hidden folders last: they often hold copies of the project (.claude/worktrees).
            folders[:] = sorted(
                (name for name in folders if name not in _SKIPPED_FOLDERS), key=lambda name: (name.startswith("."), name),
            )
            for name in sorted(names):
                path = Path(folder, name)
                below = str(path.relative_to(root))
                if path.suffix not in extensions or _is_binary_file(path) or _is_blocked_pattern(below):
                    continue
                try:
                    info = path.lstat()
                except OSError:
                    continue
                file_id = (info.st_dev, info.st_ino)
                if not S_ISREG(info.st_mode) or info.st_size > settings.file_search_max_file_bytes or file_id in seen:
                    continue
                seen.add(file_id)
                yield root, path, below


def _search_files_internal(
    settings: Settings,
    query: str,
) -> list[dict[str, object]]:
    """Internal search returning structured results with absolute paths.

    Each result dict has:
      - absolute_path: resolved path safe for internal reading
      - display_path: relative path for user-facing output
      - size: file size in bytes
      - matches: list of matching line previews
    """
    needle = query.lower()
    results: list[dict[str, object]] = []
    for _root, path, below in searchable_files(settings):
        if len(results) >= settings.file_search_max_results:
            break
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if needle not in content.lower() and needle not in path.name.lower():
            continue
        lines = [
            f"  L{i}: {line.strip()[:100]}"
            for i, line in enumerate(content.splitlines(), 1) if needle in line.lower()
        ]
        results.append({
            "absolute_path": str(path.resolve()),
            "display_path": below,
            "size": path.stat().st_size,
            "matches": lines[:3],
        })
    return results


def search_files(
    settings: Settings,
    query: str,
    *,
    operator_id: str = "",
) -> ToolResult:
    """Search for files matching query in allowed roots."""
    if not settings.file_search_enabled:
        return ToolResult(ok=False, text="⚠️ 文件搜索已禁用")

    query = query.strip()
    if not query:
        return ToolResult(ok=False, text="⚠️ 用法: /files_search <查询词>")

    results = _search_files_internal(settings, query)

    if not results:
        return ToolResult(ok=True, text=f"未找到匹配 '{query}' 的文件")

    lines = [f"搜索结果 ({len(results)} 个文件匹配 '{query}'):", ""]
    for r in results:
        lines.append(f"📄 {r['display_path']} ({r['size']} bytes)")
        lines.extend(r["matches"])  # type: ignore[arg-type]
        lines.append("")

    return ToolResult(ok=True, text=truncate(redact_text("\n".join(lines))))


def read_file(
    settings: Settings,
    path_str: str,
    *,
    operator_id: str = "",
) -> ToolResult:
    """Read a file from allowed roots."""
    if not settings.file_search_enabled:
        return ToolResult(ok=False, text="⚠️ 文件搜索已禁用")
    
    path_str = path_str.strip()
    if not path_str:
        return ToolResult(ok=False, text="⚠️ 用法: /files_read <文件路径>")
    
    allowed_roots = _get_allowed_roots(settings)
    path = Path(os.path.expanduser(path_str))
    if not path.is_absolute():
        # The way files.search shows it: below one of the roots.
        found = {
            os.path.realpath(root / path): root / path for root in allowed_roots
            if os.path.exists(root / path) and _is_path_allowed(root / path, allowed_roots)
        }
        if len(found) > 1:
            paths = "\n".join(f"  {each}" for each in found.values())
            return ToolResult(ok=False, text=f"⚠️ 有几个文件都是 {path_str}，请写完整路径:\n{paths}")
        path = next(iter(found.values()), allowed_roots[0] / path)
    
    # Check if path is allowed
    if not _is_path_allowed(path, allowed_roots):
        return ToolResult(ok=False, text=f"⚠️ 路径不在允许的搜索范围内: {path_str}")
    
    # Check blocked patterns
    if not may_read(settings, path):
        return ToolResult(ok=False, text="⚠️ 拒绝访问敏感文件")
    
    # Check if file exists
    if not os.path.exists(path):
        return ToolResult(ok=False, text=f"⚠️ 文件不存在: {path_str}")
    
    if not path.is_file():
        return ToolResult(ok=False, text=f"⚠️ 不是文件: {path_str}")
    
    # Check binary
    if _is_binary_file(path):
        return ToolResult(ok=False, text="⚠️ 跳过二进制文件")
    
    # Check size
    max_bytes = settings.file_search_max_file_bytes
    if _is_too_large(path, max_bytes):
        return ToolResult(ok=False, text=f"⚠️ 文件过大 (超过 {max_bytes} bytes)")
    
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return ToolResult(ok=False, text=f"⚠️ 读取失败: {exc}")
    
    # Truncate content
    if len(content) > max_bytes:
        content = content[:max_bytes] + "\n... [truncated]"
    
    return ToolResult(ok=True, text=truncate(redact_text(content)))


def _read_snippet_by_absolute_path(
    settings: Settings,
    absolute_path: str,
    display_path: str,
    query: str,
) -> str:
    """Read a safe snippet from an absolute path.

    Returns a formatted evidence string with display_path, or empty string
    on any safety/validation failure.
    """
    path = Path(absolute_path)

    # Verify path is still allowed (defense in depth)
    if not may_read(settings, path) or _is_blocked_pattern(display_path):
        return ""

    if not path.exists() or not path.is_file():
        return ""

    if _is_binary_file(path):
        return ""

    max_bytes = settings.file_search_max_file_bytes
    if _is_too_large(path, max_bytes):
        return ""

    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    # Extract relevant excerpt around first match
    lines = content.splitlines()
    for i, line in enumerate(lines):
        if query.lower() in line.lower():
            start = max(0, i - 2)
            end = min(len(lines), i + 8)
            excerpt = "\n".join(lines[start:end])
            return f"## {display_path}\n{excerpt}"

    return ""


def collect_file_facts(
    settings: Settings,
    operator_id: str,
    query: str,
) -> str:
    """Collect file facts for hybrid synthesis.

    Searches files using absolute paths internally, reads top snippets
    safely, and builds an evidence pack with display paths.
    Returns an evidence string suitable for Codex synthesis.
    """
    if not settings.file_search_enabled:
        return ""

    query = query.strip()
    if not query:
        return ""

    # Use internal search that returns absolute paths
    results = _search_files_internal(settings, query)
    if not results:
        return ""

    # Read top snippets using absolute paths
    evidence = []
    for r in results[:3]:
        snippet = _read_snippet_by_absolute_path(
            settings,
            str(r["absolute_path"]),
            str(r["display_path"]),
            query,
        )
        if snippet:
            evidence.append(snippet)

    if not evidence:
        return ""

    return "\n\n".join(evidence)


# --- Adapters for personal_tools/registry.py ---

async def files_list_roots_adapter(settings: Settings, arg: str, **kw) -> ToolResult:
    return list_roots(settings)


async def files_search_adapter(settings: Settings, arg: str, **kw) -> ToolResult:
    operator_id = kw.get("operator_id", "")
    return search_files(settings, arg, operator_id=operator_id)


async def files_read_adapter(settings: Settings, arg: str, **kw) -> ToolResult:
    operator_id = kw.get("operator_id", "")
    return read_file(settings, arg, operator_id=operator_id)
