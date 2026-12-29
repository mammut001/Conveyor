"""personal_tools/kb.py — Knowledge Base for Conveyor (P4.2).

SQLite-based knowledge base with FTS5 for fast full-text search.
Indexes files from allowed roots, supports hybrid synthesis.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from conveyor.core.config import Settings
from personal_tools.base import ToolResult
from conveyor.core.redaction import redact_text, truncate

logger = logging.getLogger(__name__)
_INDEX_LOCK = threading.Lock()


def _get_index_path(settings: Settings) -> Path:
    """Get KB index database path."""
    return Path(settings.kb_index_path or str(settings.codex_memory_root / "kb_index.sqlite")).expanduser().resolve()


def _init_db(db_path: Path) -> sqlite3.Connection:
    """Initialize SQLite database with FTS5 if available."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    
    # Create indexed_files table first
    conn.execute("""
        CREATE TABLE IF NOT EXISTS indexed_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            root TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime REAL NOT NULL,
            sha256 TEXT NOT NULL,
            ext TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    
    # Try to create FTS5 table for file_chunks
    try:
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS file_chunks USING fts5(
                file_path,
                chunk_index,
                text
            )
        """)
        use_fts5 = True
    except sqlite3.OperationalError:
        # FTS5 not available, fall back to regular table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS file_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                text TEXT NOT NULL
            )
        """)
        use_fts5 = False
    
    conn.commit()
    return conn


def _compute_sha256(path: Path) -> str:
    """Compute SHA256 hash of file."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(8192):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _chunk_text(text: str, chunk_size: int = 1000) -> list[str]:
    """Split text into chunks for indexing."""
    lines = text.splitlines()
    chunks = []
    current = []
    current_len = 0
    
    for line in lines:
        if current_len + len(line) > chunk_size and current:
            chunks.append("\n".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line) + 1
    
    if current:
        chunks.append("\n".join(current))
    
    return chunks


def _is_away(root: Path) -> bool:
    """Empty, or it cannot be listed: this may be a disk that is not there at the moment."""
    try:
        return not os.listdir(root)
    except OSError:
        return True


def index_files(
    settings: Settings,
    *,
    operator_id: str = "",
) -> ToolResult:
    """Index files from allowed roots."""
    if not settings.file_search_enabled:
        return ToolResult(ok=False, text="⚠️ 文件搜索已禁用")
    
    from personal_tools.file_search import _get_allowed_roots, searchable_files

    db_path = _get_index_path(settings)
    indexed = 0
    skipped = 0
    removed = 0
    errors = 0
    kept = 0
    found: set[str] = set()

    with _INDEX_LOCK:
        conn = _init_db(db_path)
        try:
            # Read before the walk: what another process adds meanwhile is not taken for deleted.
            known = [path for (path,) in conn.execute("SELECT path FROM indexed_files")]
            for root, path, _below in searchable_files(settings):
                found.add(str(path))
                try:
                    stat = path.stat()
                except OSError:
                    continue

                # Compute hash
                sha256 = _compute_sha256(path)
                if not sha256:
                    errors += 1
                    continue

                # Check if already indexed with same hash
                row = conn.execute("SELECT sha256 FROM indexed_files WHERE path = ?", (str(path),)).fetchone()
                if row and row[0] == sha256:
                    skipped += 1
                    continue

                # Read and index file
                try:
                    content = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    errors += 1
                    continue

                conn.execute("""
                    INSERT OR REPLACE INTO indexed_files (path, root, size, mtime, sha256, ext, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    str(path), str(root), stat.st_size, stat.st_mtime, sha256, path.suffix, stat.st_mtime,
                ))
                conn.execute("DELETE FROM file_chunks WHERE file_path = ?", (str(path),))
                conn.executemany(
                    "INSERT INTO file_chunks (file_path, chunk_index, text) VALUES (?, ?, ?)",
                    [(str(path), i, chunk) for i, chunk in enumerate(_chunk_text(content))],
                )
                indexed += 1

            away = [root for root in _get_allowed_roots(settings) if _is_away(root)]
            # Deleted since the last run, or not allowed any more
            for path in known:
                if path in found:
                    continue
                if any(Path(path).is_relative_to(root) for root in away):
                    kept += 1
                    continue
                conn.execute("DELETE FROM indexed_files WHERE path = ?", (path,))
                conn.execute("DELETE FROM file_chunks WHERE file_path = ?", (path,))
                removed += 1

            conn.commit()
        finally:
            conn.close()

    return ToolResult(
        ok=True,
        text=f"索引完成: 新增/更新 {indexed} 个文件, 移除 {removed} 个, 跳过 {skipped} 个, 错误 {errors} 个"
        + (f"\n另有 {kept} 个文件所在的目录现在是空的或打不开，它们的索引先留着。" if kept else "")
    )


def kb_status(
    settings: Settings,
    *,
    operator_id: str = "",
) -> ToolResult:
    """Show KB index status."""
    db_path = _get_index_path(settings)
    
    if not db_path.exists():
        return ToolResult(ok=True, text="知识库索引不存在。使用 /kb_index 创建索引。")
    
    conn = sqlite3.connect(str(db_path))
    
    file_count = conn.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0]
    chunk_count = conn.execute("SELECT COUNT(*) FROM file_chunks").fetchone()[0]
    total_size = conn.execute("SELECT SUM(size) FROM indexed_files").fetchone()[0] or 0
    
    # Get extension distribution
    ext_rows = conn.execute(
        "SELECT ext, COUNT(*) FROM indexed_files GROUP BY ext ORDER BY COUNT(*) DESC LIMIT 10"
    ).fetchall()
    
    conn.close()
    
    lines = [
        "📚 知识库状态",
        f"  索引文件数: {file_count}",
        f"  文本块数: {chunk_count}",
        f"  总大小: {total_size / 1024:.1f} KB",
        "",
        "文件类型分布:",
    ]
    for ext, count in ext_rows:
        lines.append(f"  {ext}: {count}")
    
    return ToolResult(ok=True, text="\n".join(lines))


def _matching_chunks(
    settings: Settings, db_path: Path, query: str, limit: int, *, inside_words: bool = False,
) -> list[tuple[str, int, str]]:
    """File, chunk number and text of the best matches."""
    from personal_tools.file_search import may_read

    conn = sqlite3.connect(str(db_path))
    try:
        rows = _query_chunks(conn, query, limit, inside_words)
    finally:
        conn.close()
    # The index may be older than the rules.
    return [row for row in rows if may_read(settings, Path(row[0]))]


def _query_chunks(conn: sqlite3.Connection, query: str, limit: int, inside_words: bool) -> list[tuple[str, int, str]]:
    try:
        rows = conn.execute("""
            SELECT file_path, chunk_index, text
            FROM file_chunks
            WHERE file_chunks MATCH ?
            ORDER BY rank
            LIMIT ?
        """, (query, limit)).fetchall()
    except sqlite3.OperationalError:  # no FTS5, or not a valid FTS5 query
        rows = []
    if inside_words:
        # FTS5 splits text at spaces and punctuation, so it never finds a Chinese word inside a sentence.
        more = conn.execute("""
            SELECT file_path, min(chunk_index), text
            FROM file_chunks
            WHERE instr(lower(text), lower(?))
            GROUP BY file_path
            LIMIT ?
        """, (query, limit)).fetchall()
        rows += [row for row in more if row not in rows][:limit - len(rows)]
    return rows


def search_kb(
    settings: Settings,
    query: str,
    *,
    operator_id: str = "",
) -> ToolResult:
    """Search knowledge base."""
    if not settings.file_search_enabled:
        return ToolResult(ok=False, text="⚠️ 文件搜索已禁用")
    
    query = query.strip()
    if not query:
        return ToolResult(ok=False, text="⚠️ 用法: /kb_search <查询词>")
    
    db_path = _get_index_path(settings)
    if not db_path.exists():
        return ToolResult(ok=False, text="⚠️ 知识库索引不存在。使用 /kb_index 创建索引。")
    
    rows = _matching_chunks(settings, db_path, query, settings.file_search_max_results, inside_words=True)
    if not rows:
        return ToolResult(ok=True, text=f"知识库中未找到匹配 '{query}' 的内容")
    
    lines = [f"知识库搜索结果 ({len(rows)} 条匹配):", ""]
    for file_path, chunk_index, text in rows:
        rel_path = Path(file_path).name
        lines.append(f"📄 {rel_path} (chunk {chunk_index})")
        # Show first few lines of matching chunk
        preview = "\n".join(text.splitlines()[:5])
        lines.append(f"  {preview[:200]}")
        lines.append("")
    
    return ToolResult(ok=True, text=truncate(redact_text("\n".join(lines))))


def collect_kb_facts(
    settings: Settings,
    operator_id: str,
    query: str,
) -> str:
    """Collect KB facts for hybrid synthesis."""
    if not settings.file_search_enabled:
        return ""
    
    query = query.strip()
    if not query:
        return ""
    
    db_path = _get_index_path(settings)
    if not db_path.exists():
        return ""
    
    # Words inside a sentence are left to collect_file_facts, which reads the files as they are now.
    rows = _matching_chunks(settings, db_path, query, 5)
    if not rows:
        return ""
    
    evidence = []
    for file_path, chunk_index, text in rows:
        rel_path = Path(file_path).name
        evidence.append(f"## {rel_path} (chunk {chunk_index})\n{text[:2000]}")
    
    return "\n\n".join(evidence)


def collect_evidence(
    settings: Settings,
    operator_id: str,
    query: str,
) -> str:
    """Collect evidence for hybrid synthesis, preferring KB when available.

    Strategy:
    1. Try collect_kb_facts if KB index exists
    2. Fallback to collect_file_facts
    3. Return evidence pack suitable for Codex hybrid synthesis
    """
    if not settings.file_search_enabled:
        return ""

    query = query.strip()
    if not query:
        return ""

    # Try KB first
    kb_evidence = collect_kb_facts(settings, operator_id, query)
    if kb_evidence:
        return kb_evidence

    # Fallback to direct file search
    from personal_tools.file_search import collect_file_facts
    return collect_file_facts(settings, operator_id, query)


# --- Adapters for personal_tools/registry.py ---

async def kb_index_adapter(settings: Settings, arg: str, **kw) -> ToolResult:
    operator_id = kw.get("operator_id", "")
    return index_files(settings, operator_id=operator_id)


async def kb_status_adapter(settings: Settings, arg: str, **kw) -> ToolResult:
    operator_id = kw.get("operator_id", "")
    return kb_status(settings, operator_id=operator_id)


async def kb_search_adapter(settings: Settings, arg: str, **kw) -> ToolResult:
    operator_id = kw.get("operator_id", "")
    return search_kb(settings, arg, operator_id=operator_id)


async def kb_collect_facts_adapter(settings: Settings, arg: str, **kw) -> ToolResult:
    """Adapter for kb.collect_facts tool.

    Returns [HYBRID_PROMPT] prefix for Codex synthesis when evidence is found.
    """
    operator_id = kw.get("operator_id", "")
    query = arg.strip()
    if not query:
        return ToolResult(ok=False, text="⚠️ 用法: /kb_collect_facts <查询词>")

    evidence = collect_evidence(settings, operator_id, query)
    if not evidence:
        return ToolResult(ok=True, text=f"未找到匹配 '{query}' 的本地文档证据")

    prompt = (
        f"根据以下本地文档证据回答用户问题。\n"
        f"问题: {query}\n\n"
        f"---\n\n{evidence}\n\n---\n\n"
        f"请基于以上证据给出简洁准确的回答，引用文件路径。如果证据不足请说明。"
    )
    return ToolResult(ok=True, text=f"[HYBRID_PROMPT]{prompt}")
