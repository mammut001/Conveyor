"""Screenshot metadata and persistence helpers for desktop_cua."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from conveyor.core.config import Settings


def _png_dimensions(png: bytes) -> tuple[int | None, int | None]:
    if len(png) < 24 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        return None, None
    if png[12:16] != b"IHDR":
        return None, None
    width = int.from_bytes(png[16:20], "big")
    height = int.from_bytes(png[20:24], "big")
    return width, height


def _prepare_cua_screenshot_path(settings: Settings) -> dict:
    from conveyor.desktop.desktop_screenshot import ensure_screenshot_dir

    try:
        screenshot_dir = ensure_screenshot_dir(settings)
        screenshot_id = (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-cua-"
            + uuid.uuid4().hex[:8]
        )
        png_path = (screenshot_dir / f"{screenshot_id}.png").resolve()
        return {"ok": True, "screenshot_id": screenshot_id, "path": str(png_path)}
    except Exception as exc:
        return {"ok": False, "error": f"screenshot_path_error:{type(exc).__name__}"}


def _record_existing_cua_screenshot(
    settings: Settings,
    png_path: Path,
    screenshot_id: str,
    *,
    node_id: str,
) -> dict:
    try:
        png = png_path.read_bytes()
        sha = hashlib.sha256(png).hexdigest()
        width, height = _png_dimensions(png)
        meta_path = png_path.with_suffix(".json")
        created_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        metadata = {
            "ok": True,
            "screenshot_id": screenshot_id,
            "path": str(png_path),
            "metadata_path": str(meta_path),
            "sha256": sha,
            "width": width,
            "height": height,
            "display_id": "cua-driver",
            "created_at": created_at,
            "node_id": node_id,
            "helper_version": "cua-driver",
            "bytes": len(png),
        }
        tmp_path = meta_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(meta_path)
        return metadata
    except Exception as exc:
        return {"ok": False, "error": f"screenshot_record_error:{type(exc).__name__}"}


def _save_cua_screenshot(settings: Settings, png: bytes, *, node_id: str) -> dict:
    from conveyor.desktop.desktop_screenshot import ensure_screenshot_dir

    try:
        screenshot_dir = ensure_screenshot_dir(settings)
        screenshot_id = (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-cua-"
            + uuid.uuid4().hex[:8]
        )
        png_path = (screenshot_dir / f"{screenshot_id}.png").resolve()
        meta_path = (screenshot_dir / f"{screenshot_id}.json").resolve()
        png_path.write_bytes(png)
        sha = hashlib.sha256(png).hexdigest()
        width, height = _png_dimensions(png)
        created_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        metadata = {
            "ok": True,
            "screenshot_id": screenshot_id,
            "path": str(png_path),
            "metadata_path": str(meta_path),
            "sha256": sha,
            "width": width,
            "height": height,
            "display_id": "cua-driver",
            "created_at": created_at,
            "node_id": node_id,
            "helper_version": "cua-driver",
            "bytes": len(png),
        }
        tmp_path = meta_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(meta_path)
        return metadata
    except Exception as exc:
        return {"ok": False, "error": f"screenshot_save_error:{type(exc).__name__}"}
