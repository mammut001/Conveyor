"""Stored webhook triggers of routines: their policy, secrets and receipts."""
from __future__ import annotations

import json
import re
import time
from typing import Any

from conveyor.core.routines_hooks import create_or_rotate_hook
from conveyor.core.routines_store import _connect, init_db

MAX_PER_HOOK = 30
MAX_GLOBAL = 120


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "hooks_enabled", False) and getattr(settings, "routines_enabled", False))


def _db(settings):
    init_db(settings)
    conn = _connect(settings)
    with conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS routine_hook_policies (
            hook_id TEXT PRIMARY KEY,
            paused INTEGER NOT NULL DEFAULT 0,
            event_filter_json TEXT NOT NULL DEFAULT '{}',
            mode TEXT NOT NULL DEFAULT 'generic'
        );
        CREATE TABLE IF NOT EXISTS routine_hook_secret_claims (
            hook_id TEXT PRIMARY KEY, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS routine_hook_receipts (
            hook_id TEXT NOT NULL, delivery_id TEXT NOT NULL,
            accepted_at REAL NOT NULL, PRIMARY KEY (hook_id, delivery_id)
        );
        CREATE INDEX IF NOT EXISTS idx_hook_receipts_time ON routine_hook_receipts(accepted_at);
        """)
        # Existing installations already have policies without this column.
        columns = {r[1] for r in conn.execute("PRAGMA table_info(routine_hook_policies)")}
        if "mode" not in columns:
            conn.execute("ALTER TABLE routine_hook_policies ADD COLUMN mode TEXT NOT NULL DEFAULT 'generic'")
    return conn


def validate_mode(mode):
    if mode not in ("generic", "github"):
        raise ValueError("mode must be generic or github")
    return mode


def validate_filter(value):
    if value is None:
        return {}
    if not isinstance(value, dict) or set(value) - {"event", "actions", "branch"}:
        raise ValueError("filter must contain only event, actions, branch")
    result = {}
    if "event" in value:
        event = value["event"]
        if not isinstance(event, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", event):
            raise ValueError("invalid event filter")
        result["event"] = event
    if "actions" in value:
        actions = value["actions"]
        if not isinstance(actions, list) or not 1 <= len(actions) <= 20 or any(
            not isinstance(a, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", a) for a in actions
        ):
            raise ValueError("actions must be 1-20 valid action names")
        result["actions"] = list(dict.fromkeys(actions))
    if "branch" in value:
        branch = value["branch"]
        if not isinstance(branch, str) or not re.fullmatch(r"refs/heads/[A-Za-z0-9_./-]{1,180}", branch) or ".." in branch:
            raise ValueError("invalid branch ref")
        result["branch"] = branch
    if ("branch" in result or "actions" in result) and "event" not in result:
        raise ValueError("event required for actions/branch filter")
    if "branch" in result and result["event"] != "push":
        raise ValueError("branch filtering only supports push")
    return result


def _policy(conn, hook_id):
    row = conn.execute("SELECT paused,event_filter_json,mode FROM routine_hook_policies WHERE hook_id=?", (hook_id,)).fetchone()
    return {"paused": bool(row["paused"]), "filter": json.loads(row["event_filter_json"]),
            "mode": row["mode"]} if row else {"paused": False, "filter": {}, "mode": "generic"}


def get_hook(settings, hook_id):
    conn = _db(settings)
    try:
        row = conn.execute(
            "SELECT h.*, r.enabled AS routine_enabled FROM routine_hooks h "
            "JOIN routines r ON r.id=h.routine_id WHERE h.hook_id=?", (hook_id,),
        ).fetchone()
        return {**dict(row), **_policy(conn, hook_id)} if row else None
    finally:
        conn.close()


def list_hooks(settings):
    conn = _db(settings)
    try:
        rows = conn.execute(
            "SELECT h.hook_id,h.routine_id,h.created_at,h.last_fired_at,h.fire_count,"
            "r.name,r.enabled AS routine_enabled FROM routine_hooks h "
            "JOIN routines r ON r.id=h.routine_id ORDER BY h.routine_id"
        ).fetchall()
        return [{**dict(row), **_policy(conn, row["hook_id"]),
                 "routine_enabled": bool(row["routine_enabled"]),
                 "path": "/hooks/" + row["hook_id"]} for row in rows]
    finally:
        conn.close()


def create_hook(settings, routine_id, event_filter=None, mode="generic", *, claim_in_web=False):
    filt = validate_filter(event_filter)
    mode = validate_mode(mode)
    # Existing routines store generates random secret and chmods routines.db 0600.
    hook = create_or_rotate_hook(settings, routine_id)
    conn = _db(settings)
    try:
        with conn:
            conn.execute("DELETE FROM routine_hook_policies WHERE hook_id NOT IN (SELECT hook_id FROM routine_hooks)")
            conn.execute("DELETE FROM routine_hook_secret_claims WHERE hook_id NOT IN (SELECT hook_id FROM routine_hooks)")
            conn.execute("INSERT OR REPLACE INTO routine_hook_policies(hook_id,paused,event_filter_json,mode) VALUES (?,0,?,?)",
                         (hook["hook_id"], json.dumps(filt), mode))
            if claim_in_web:
                conn.execute("INSERT INTO routine_hook_secret_claims(hook_id,created_at) VALUES (?,?)",
                             (hook["hook_id"], time.time()))
        return {**hook, "paused": False, "filter": filt, "mode": mode}
    finally:
        conn.close()


def claim_secret_once(settings, hook_id):
    """Consume a web-only secret claim atomically; never return it to chat."""
    conn = _db(settings)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT h.secret FROM routine_hook_secret_claims c "
                "JOIN routine_hooks h ON h.hook_id=c.hook_id WHERE c.hook_id=?", (hook_id,)
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM routine_hook_secret_claims WHERE hook_id=?", (hook_id,))
            return row["secret"]
    finally:
        conn.close()


def rotate_hook(settings, hook_id, *, claim_in_web=False):
    old = get_hook(settings, hook_id)
    if not old:
        raise KeyError("hook not found")
    fresh = create_hook(settings, old["routine_id"], old["filter"], old["mode"], claim_in_web=claim_in_web)
    if old["paused"]:
        set_paused(settings, fresh["hook_id"], True)
        fresh["paused"] = True
    return fresh


def set_paused(settings, hook_id, paused):
    conn = _db(settings)
    try:
        with conn:
            if not conn.execute("SELECT 1 FROM routine_hooks WHERE hook_id=?", (hook_id,)).fetchone():
                raise KeyError("hook not found")
            conn.execute("INSERT INTO routine_hook_policies(hook_id,paused) VALUES (?,?) "
                         "ON CONFLICT(hook_id) DO UPDATE SET paused=excluded.paused",
                         (hook_id, int(paused)))
        return {"hook_id": hook_id, "paused": bool(paused)}
    finally:
        conn.close()


def delete_hook(settings, hook_id):
    conn = _db(settings)
    try:
        with conn:
            result = conn.execute("DELETE FROM routine_hooks WHERE hook_id=?", (hook_id,))
            conn.execute("DELETE FROM routine_hook_policies WHERE hook_id=?", (hook_id,))
            conn.execute("DELETE FROM routine_hook_secret_claims WHERE hook_id=?", (hook_id,))
        return result.rowcount > 0
    finally:
        conn.close()


def event_matches(filt, event, payload):
    return (not filt.get("event") or filt["event"] == event) and (
        not filt.get("actions") or payload.get("action") in filt["actions"]
    ) and (not filt.get("branch") or payload.get("ref") == filt["branch"])


def reserve_delivery(settings, hook_id, delivery_id, now=None):
    """Atomically claim nonce and enforce per-hook/global rolling-minute limits."""
    t = time.time() if now is None else now
    conn = _db(settings)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM routine_hook_receipts WHERE accepted_at < ?", (t - 7 * 86400,))
            if conn.execute("SELECT 1 FROM routine_hook_receipts WHERE hook_id=? AND delivery_id=?",
                            (hook_id, delivery_id)).fetchone():
                return "replay"
            if conn.execute("SELECT count(*) FROM routine_hook_receipts WHERE hook_id=? AND accepted_at>?",
                            (hook_id, t - 60)).fetchone()[0] >= MAX_PER_HOOK:
                return "rate"
            if conn.execute("SELECT count(*) FROM routine_hook_receipts WHERE accepted_at>?",
                            (t - 60,)).fetchone()[0] >= MAX_GLOBAL:
                return "rate"
            conn.execute("INSERT INTO routine_hook_receipts VALUES (?,?,?)", (hook_id, delivery_id, t))
            return "ok"
    finally:
        conn.close()


def delivery_status(settings, hook_id, delivery_id, now=None):
    """Read-only admission check, before routine-busy (does not burn nonce)."""
    t = time.time() if now is None else now
    conn = _db(settings)
    try:
        if conn.execute("SELECT 1 FROM routine_hook_receipts WHERE hook_id=? AND delivery_id=?",
                        (hook_id, delivery_id)).fetchone():
            return "replay"
        if conn.execute("SELECT count(*) FROM routine_hook_receipts WHERE hook_id=? AND accepted_at>?",
                        (hook_id, t - 60)).fetchone()[0] >= MAX_PER_HOOK:
            return "rate"
        if conn.execute("SELECT count(*) FROM routine_hook_receipts WHERE accepted_at>?",
                        (t - 60,)).fetchone()[0] >= MAX_GLOBAL:
            return "rate"
        return "ok"
    finally:
        conn.close()
