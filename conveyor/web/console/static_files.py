"""Static file and manifest serving for the Web Console."""
from __future__ import annotations

import gzip
import mimetypes
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any

_COMPRESSIBLE_CONTENT_TYPES = frozenset({
    "application/javascript",
    "application/json",
    "image/svg+xml",
    "application/manifest+json",
})
_STATIC_GZIP_CACHE_MAX = 64
_STATIC_GZIP_CACHE: dict[tuple[str, int], bytes] = {}
_STATIC_GZIP_LOCK = threading.Lock()


def _is_compressible_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type.startswith("text/") or media_type in _COMPRESSIBLE_CONTENT_TYPES


def serve_manifest(handler: Any, static_root: Path) -> None:
    candidate = (static_root / "manifest.webmanifest").resolve()
    if not candidate.is_file():
        candidate = (Path(__file__).resolve().parents[3] / "web" / "public" / "manifest.webmanifest").resolve()
    if not candidate.is_file():
        handler._json(HTTPStatus.NOT_FOUND, {"error": "manifest not found"})
        return
    data = candidate.read_bytes()
    handler._headers(HTTPStatus.OK, "application/manifest+json", len(data))
    handler.wfile.write(data)


def serve_static(handler: Any, path: str, static_root: Path) -> None:
    relative = path.lstrip("/") or "index.html"
    candidate = (static_root / relative).resolve()
    if static_root.resolve() not in candidate.parents and candidate != static_root.resolve():
        handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        return
    if not candidate.is_file() and relative == "sw.js":
        candidate = (Path(__file__).resolve().parents[3] / "web" / "public" / "sw.js").resolve()
        if not candidate.is_file():
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
    if not candidate.is_file():
        candidate = static_root / "index.html"
    if not candidate.is_file():
        handler._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "frontend not built"})
        return
    content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
    header_type = f"{content_type}; charset=utf-8" if content_type.startswith("text/") else content_type
    extra_headers: list[tuple[str, str]] | None = [("Cache-Control", "no-store")] if relative == "sw.js" else None
    if handler._accepts_gzip() and _is_compressible_content_type(content_type):
        stat = candidate.stat()
        if stat.st_size >= 1024:
            cache_key = (str(candidate), stat.st_mtime_ns)
            with _STATIC_GZIP_LOCK:
                compressed = _STATIC_GZIP_CACHE.get(cache_key)
            if compressed is None:
                compressed = gzip.compress(candidate.read_bytes(), compresslevel=5, mtime=0)
                with _STATIC_GZIP_LOCK:
                    if cache_key not in _STATIC_GZIP_CACHE and len(_STATIC_GZIP_CACHE) >= _STATIC_GZIP_CACHE_MAX:
                        _STATIC_GZIP_CACHE.clear()
                    _STATIC_GZIP_CACHE[cache_key] = compressed
            data = compressed
            extra_headers = [*(extra_headers or []), ("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")]
        else:
            data = candidate.read_bytes()
    else:
        data = candidate.read_bytes()
    handler._headers(HTTPStatus.OK, header_type, len(data), extra_headers=extra_headers)
    handler.wfile.write(data)
