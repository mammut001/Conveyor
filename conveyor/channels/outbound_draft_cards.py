"""Durable, one-shot human-controlled outbound drafts (default off).

Only the web API or a human confirmation callback can claim a draft.  A claim
is committed before the network call: failures/timeouts are NEVER retried.
"""
from __future__ import annotations

import asyncio
import email.utils
from email.message import EmailMessage
import hmac
import json
import os
from pathlib import Path
import smtplib
import sqlite3
import time
from typing import Any
from uuid import uuid4

from conveyor.core import outbound_policy
from conveyor.core.outbound_policy import (
    canonical_json, fingerprint, recipients_of, repo_allowed, repo_editable,
)
from conveyor.core.redaction import redact_text


def enabled(settings: Any) -> bool:
    return bool(getattr(settings, "draft_cards_enabled", False))


def expiry_seconds(settings: Any) -> int:
    return max(300, min(7 * 86400, int(getattr(settings, "draft_cards_ttl_seconds", 86400))))


def _path(settings: Any) -> Path:
    return Path(settings.codex_memory_root) / "outbound_drafts.db"


def _connection(settings: Any) -> sqlite3.Connection:
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    if path.exists():
        os.chmod(path, 0o600)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=5000")
    # No persistent WAL with plaintext outbound content.
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("""CREATE TABLE IF NOT EXISTS outbound_drafts (
        token TEXT PRIMARY KEY, tool TEXT NOT NULL, draft TEXT NOT NULL,
        original_hash TEXT NOT NULL, sent_hash TEXT, status TEXT NOT NULL,
        created REAL NOT NULL, expires REAL NOT NULL, result TEXT
    )""")
    return db


def _mcp_spec(settings: Any, tool: str) -> Any:
    from mcp_client import get_mcp_tool_spec
    return get_mcp_tool_spec(settings, tool)


def is_outbound(settings: Any, tool: str) -> bool:
    return outbound_policy.is_outbound(settings, tool, mcp_spec=_mcp_spec)


def _parse(settings: Any, tool: str, arg: str) -> dict[str, str]:
    return outbound_policy.parse(settings, tool, arg, outbound=is_outbound)


def validate(settings: Any, tool: str, payload: Any) -> dict[str, str]:
    return outbound_policy.validate(settings, tool, payload, outbound=is_outbound)


def register(settings: Any, pending: Any) -> bool:
    if not (enabled(settings) and is_outbound(settings, pending.tool_name)):
        return False
    draft = _parse(settings, pending.tool_name, pending.arg)
    with _connection(settings) as conn:
        conn.execute("INSERT INTO outbound_drafts VALUES(?,?,?,?,?,?,?,?,?)",
                     (pending.token, pending.tool_name, canonical_json(draft), fingerprint(draft),
                      None, "pending", pending.created_at, pending.expires_at, None))
    return True


def is_draft_token(settings: Any, token: str) -> bool:
    if not _path(settings).exists():
        return False
    with _connection(settings) as conn:
        return conn.execute("SELECT 1 FROM outbound_drafts WHERE token=?", (token,)).fetchone() is not None


def list_items(settings: Any) -> list[dict[str, Any]]:
    if not enabled(settings):
        return []
    with _connection(settings) as conn:
        conn.execute("UPDATE outbound_drafts SET status='expired', draft='{}' WHERE status='pending' AND expires<=?",
                     (time.time(),))
        rows = conn.execute("SELECT * FROM outbound_drafts WHERE status='pending' ORDER BY created DESC").fetchall()
        incidents = conn.execute(
            "SELECT * FROM outbound_drafts WHERE status IN ('sending','needs_reconciliation') ORDER BY created DESC LIMIT 30"
        ).fetchall()
    pending_items = [{
        "id": r["token"], "kind": "tool", "source": "chat",
        "tool_name": r["tool"], "summary": "Outbound draft · human Send required",
        "danger": "write", "draft": json.loads(r["draft"]), "draft_hash": r["original_hash"],
        "draft_card": True, "editable": True, "arg": "[outbound draft]",
        "created_at": r["created"], "expires_at": r["expires"],
        "save_only": False,
        "repo_editable": (r["tool"] in ("github.comment", "github.create_issue") and
                          repo_editable(settings, json.loads(r["draft"])["repo"])),
    } for r in rows]
    pending_items.extend({
        "id": r["token"], "kind": "reconciliation", "source": "chat",
        "tool_name": r["tool"], "summary": "Outbound status uncertain — inspect destination; do not retry",
        "danger": "write", "editable": False, "draft": None,
        "arg": "Sending or outcome uncertain; no automatic retry",
        "created_at": r["created"], "expires_at": None,
    } for r in incidents)
    return pending_items


def _claim(settings: Any, token: str, expected_hash: str, edited: Any, decision: str) -> tuple[str, dict[str, str]] | None:
    conn = _connection(settings)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM outbound_drafts WHERE token=?", (token,)).fetchone()
        if row is None:
            raise KeyError("Draft not found")
        if row["status"] != "pending" or row["expires"] <= time.time():
            raise ValueError("Draft already decided or expired")
        if not isinstance(expected_hash, str) or not hmac.compare_digest(row["original_hash"], expected_hash):
            raise ValueError("Draft hash mismatch; reload")
        tool = row["tool"]
        if decision == "deny":
            conn.execute("UPDATE outbound_drafts SET status='denied', draft='{}' WHERE token=?", (token,))
            conn.execute("COMMIT")
            return None
        if decision != "send":
            raise ValueError("Save only is not supported for this transport")
        payload = validate(settings, tool, edited)
        if tool in ("github.comment", "github.create_issue"):
            original_repo = json.loads(row["draft"])["repo"]
            if (payload["repo"].lower() != original_repo.lower() and
                    not (getattr(settings, "outbound_allowlist", "") and
                         repo_allowed(settings, payload["repo"]))):
                raise ValueError("GitHub repo is fixed to the original draft unless explicitly allowlisted")
        sent_hash = fingerprint(payload)
        conn.execute("UPDATE outbound_drafts SET status='sending', draft=?, sent_hash=? WHERE token=?",
                     (canonical_json(payload), sent_hash, token))
        conn.execute("COMMIT")
        return tool, payload
    except Exception:
        conn.execute("ROLLBACK") if conn.in_transaction else None
        raise
    finally:
        conn.close()


def _finish(settings: Any, token: str, status: str, result: str) -> None:
    with _connection(settings) as conn:
        conn.execute("UPDATE outbound_drafts SET status=?, draft='{}', result=? WHERE token=? AND status='sending'",
                     (status, redact_text(result)[:1500], token))
    try:
        from conveyor.channels import approval_relay
        approval_relay.mark_local(settings, token, "done" if status == "sent" else "failed", result_preview=result)
    except Exception:
        pass


def _send_email(settings: Any, draft: dict[str, str]) -> str:
    from personal_tools.email_smtp import _check_config
    error = _check_config(settings)
    if error:
        raise ValueError(error)
    msg = EmailMessage()
    msg["From"] = settings.gmail_address
    msg["To"] = draft["to"]
    if draft["cc"]:
        msg["Cc"] = draft["cc"]
    msg["Subject"] = draft["subject"]
    msg["Date"] = email.utils.formatdate(localtime=False)
    from_address = email.utils.parseaddr(msg.get("From", ""))[1]
    domain = from_address.rsplit("@", 1)[1] if "@" in from_address else "conveyor.invalid"
    # make_msgid() includes the process ID even when passed idstring and domain.
    msg["Message-ID"] = f"<{uuid4().hex}@{domain}>"
    msg.set_content(draft["body"])
    recipients = sum((recipients_of(draft[k]) for k in ("to", "cc", "bcc")), [])
    with smtplib.SMTP(settings.gmail_smtp_host, settings.gmail_smtp_port, timeout=30) as client:
        client.ehlo()
        client.starttls()
        client.ehlo()
        client.login(settings.gmail_address, settings.gmail_app_password)
        client.send_message(msg, to_addrs=recipients)
    return "Email sent"


def _send_issue(settings: Any, draft: dict[str, str]) -> str:
    from personal_tools.github_tools import _check_config, _github_request
    err = _check_config(settings)
    if err:
        raise ValueError(err)
    owner, repo = draft["repo"].split("/")
    ok, data = _github_request(settings, "POST",
        f"/repos/{owner}/{repo}/issues",
        json_body={"title": draft["title"], "body": draft["body"]})
    if not ok:
        raise RuntimeError("GitHub issue outcome uncertain: " + redact_text(str(data))[:160])
    return "GitHub issue created"


def _send_comment(settings: Any, draft: dict[str, str]) -> str:
    from personal_tools.github_tools import _check_config, _github_request
    err = _check_config(settings)
    if err:
        raise ValueError(err)
    owner, repo = draft["repo"].split("/")
    ok, data = _github_request(settings, "POST",
        f"/repos/{owner}/{repo}/issues/{int(draft['number'])}/comments",
        json_body={"body": draft["body"]})
    if not ok:
        raise RuntimeError("GitHub comment outcome uncertain: " + redact_text(str(data))[:160])
    return "GitHub comment sent"


async def submit(settings: Any, token: str, *, expected_hash: str,
                 draft: Any, decision: str = "send") -> dict[str, str]:
    claimed = _claim(settings, token, expected_hash, draft, decision)
    if claimed is None:
        try:
            from conveyor.channels import approval_relay
            approval_relay.mark_local(settings, token, "cancelled")
        except Exception:
            pass
        return {"status": "denied", "result": "Draft denied"}
    tool, edited = claimed
    try:
        if tool == "email.send":
            result = await asyncio.to_thread(_send_email, settings, edited)
        elif tool == "github.comment":
            result = await asyncio.to_thread(_send_comment, settings, edited)
        elif tool == "github.create_issue":
            result = await asyncio.to_thread(_send_issue, settings, edited)
        else:
            from mcp_client import run_mcp_tool
            result = await run_mcp_tool(settings, tool, edited["payload"])
        _finish(settings, token, "sent", result)
        return {"status": "sent", "result": redact_text(str(result))[:1500]}
    except Exception:
        # Even transport exceptions can follow a successful remote write.
        _finish(settings, token, "needs_reconciliation", "Outcome uncertain; do not retry")
        return {"status": "needs_reconciliation", "result": "Outcome uncertain; do not retry"}


async def approve_original(settings: Any, token: str) -> dict[str, str]:
    """Telegram/Feishu human Approve: original hash only; never editable there."""
    with _connection(settings) as conn:
        row = conn.execute("SELECT original_hash, draft FROM outbound_drafts WHERE token=?", (token,)).fetchone()
        if row is None:
            return {"status": "missing", "result": "Use Web Approval Inbox"}
        payload = json.loads(row["draft"])
    try:
        return await submit(settings, token, expected_hash=row["original_hash"], draft=payload)
    except (KeyError, ValueError) as exc:
        return {"status": "conflict", "result": str(exc)}


def deny(settings: Any, token: str) -> None:
    with _connection(settings) as conn:
        conn.execute("UPDATE outbound_drafts SET status='denied', draft='{}' WHERE token=? AND status='pending'", (token,))
