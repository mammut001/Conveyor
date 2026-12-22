"""Webhook registration, signature verification, replay protection, and payload formatting."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
from typing import Any

from conveyor.automation.routines_store import _connect, init_db
from conveyor.core.redaction import redact_text, truncate


def create_or_rotate_hook(settings: Any, routine_id: int) -> dict[str, Any]:
    """Create or rotate a webhook for a routine. Returns {hook_id, secret, path, ...}."""
    init_db(settings)
    conn = _connect(settings)
    try:
        with conn:
            row = conn.execute("SELECT id FROM routines WHERE id = ?", (routine_id,)).fetchone()
            if row is None:
                raise KeyError(f"routine #{routine_id} not found")
            hook_id = secrets.token_urlsafe(18)
            secret = secrets.token_urlsafe(32)
            created_at = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT INTO routine_hooks (routine_id, hook_id, secret, created_at, last_fired_at, fire_count)
                VALUES (?, ?, ?, ?, NULL, 0)
                ON CONFLICT(routine_id) DO UPDATE SET
                    hook_id = excluded.hook_id,
                    secret = excluded.secret,
                    created_at = excluded.created_at,
                    last_fired_at = NULL,
                    fire_count = 0
                """,
                (routine_id, hook_id, secret, created_at),
            )
            return {
                "routine_id": routine_id,
                "hook_id": hook_id,
                "secret": secret,
                "created_at": created_at,
                "last_fired_at": None,
                "fire_count": 0,
                "path": f"/hooks/{hook_id}",
            }
    finally:
        conn.close()


def delete_hook(settings: Any, routine_id: int) -> bool:
    """Delete webhook for a routine. Returns True if deleted, False if not found."""
    init_db(settings)
    conn = _connect(settings)
    try:
        with conn:
            cur = conn.execute("DELETE FROM routine_hooks WHERE routine_id = ?", (routine_id,))
            return cur.rowcount > 0
    finally:
        conn.close()


def get_hook_by_id(settings: Any, hook_id: str) -> dict[str, Any] | None:
    """Retrieve hook by hook_id."""
    init_db(settings)
    conn = _connect(settings)
    try:
        row = conn.execute(
            "SELECT routine_id, hook_id, secret, created_at, last_fired_at, fire_count FROM routine_hooks WHERE hook_id = ?",
            (hook_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(row)
    finally:
        conn.close()


def record_hook_fired(settings: Any, hook_id: str, now_iso: str | None = None) -> None:
    """Update last_fired_at and increment fire_count for a hook."""
    init_db(settings)
    now_ts = now_iso or datetime.now(timezone.utc).isoformat()
    conn = _connect(settings)
    try:
        with conn:
            conn.execute(
                "UPDATE routine_hooks SET last_fired_at = ?, fire_count = fire_count + 1 WHERE hook_id = ?",
                (now_ts, hook_id),
            )
    finally:
        conn.close()


def verify_signature(secret: str, body: bytes, header_value: str) -> bool:
    """Verify HMAC-SHA256 signature from X-Conveyor-Signature or X-Hub-Signature-256."""
    if not header_value or not isinstance(header_value, str):
        return False
    header_val = header_value.strip()
    prefix = "sha256="
    if not header_val.lower().startswith(prefix):
        return False
    sig_hex = header_val[len(prefix):].strip()
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig_hex.lower(), expected.lower())


def delivery_seen(settings: Any, hook_id: str, delivery_id: str) -> bool:
    """True when this delivery id was already accepted for the hook (read-only)."""
    init_db(settings)
    conn = _connect(settings)
    try:
        row = conn.execute(
            "SELECT 1 FROM routine_hook_deliveries WHERE hook_id = ? AND delivery_id = ?",
            (hook_id, delivery_id),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def record_delivery(settings: Any, hook_id: str, delivery_id: str) -> bool:
    """Record webhook delivery id for replay protection. Prunes >7 days old. Returns False if already seen."""
    init_db(settings)
    now_iso = datetime.now(timezone.utc).isoformat()
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    conn = _connect(settings)
    try:
        with conn:
            existing = conn.execute(
                "SELECT 1 FROM routine_hook_deliveries WHERE hook_id = ? AND delivery_id = ?",
                (hook_id, delivery_id),
            ).fetchone()
            if existing is not None:
                return False
            conn.execute(
                "INSERT INTO routine_hook_deliveries (hook_id, delivery_id, received_at) VALUES (?, ?, ?)",
                (hook_id, delivery_id, now_iso),
            )
            conn.execute("DELETE FROM routine_hook_deliveries WHERE received_at < ?", (cutoff_iso,))
            return True
    finally:
        conn.close()


def format_webhook_payload(raw_body: bytes) -> str:
    """Format webhook payload: UTF-8, pretty-printed JSON if applicable, capped at 4000, secrets redacted, </webhook-event neutralized."""
    text = raw_body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
        text = json.dumps(parsed, indent=2, ensure_ascii=False)
    except Exception:
        pass
    text = redact_text(text)  # redact before truncating so a cut secret cannot survive
    text = truncate(text, 4000)
    text = re.sub(r"<\s*/\s*webhook-event", "&lt;/webhook-event", text, flags=re.IGNORECASE)
    return text
