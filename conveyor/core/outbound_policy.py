"""What counts as an outbound send, and which destinations are allowed.

Only rules: the draft cards (conveyor.channels.outbound_draft_cards) and the
senders apply them. The callables are required arguments, so a caller that
forgets one fails instead of treating a send as harmless.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any, Callable

from conveyor.core.redaction import redact_text

ADDRESS = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_BODY = 20000
MAX_JSON = 64000


def is_outbound(settings: Any, tool: str, *, mcp_spec: Callable[[Any, str], Any]) -> bool:
    """Whether running the tool sends something to the outside world.

    ``mcp_spec(settings, tool)`` looks up an MCP tool; it is only called for one.
    """
    if tool in ("email.send", "github.comment", "github.create_issue"):
        return True
    if tool.startswith("mcp."):
        try:
            spec = mcp_spec(settings, tool)
            tags = spec.annotations.get("tags", []) if spec else []
            configured = getattr(settings, "mcp_outbound_tools", ()) or ()
            return bool(spec and spec.danger.value != "read" and (
                spec.annotations.get("outbound") is True or
                (isinstance(tags, list) and "outbound" in tags) or
                tool.replace(".", "__", 2) in configured
            ))
        except Exception:
            return False
    # Telegram/Feishu transport replies are NOT registered agent tools; they
    # continue to serve confirmations, not as an outbound-send bypass.
    return False


def recipients_of(raw: str, *, required: bool = False) -> list[str]:
    if not isinstance(raw, str) or len(raw) > 2000 or "\r" in raw or "\n" in raw:
        raise ValueError("Invalid recipient header")
    if not raw.strip():
        if required:
            raise ValueError("To is required")
        return []
    values = [s.strip() for s in raw.split(",")]
    if len(values) > 50 or any(not ADDRESS.fullmatch(v) for v in values):
        raise ValueError("Invalid email address (use comma-separated addresses)")
    return values


def check_allowlist(settings: Any, recipients: list[str]) -> None:
    raw = str(getattr(settings, "outbound_allowlist", "") or "").strip()
    if not raw:
        return
    rules = [r.strip().lower().lstrip("@") for r in raw.split(",") if r.strip()]
    if not rules or not recipients:
        raise ValueError("Outbound allowlist requires known recipients")
    for address in recipients:
        local, domain = address.lower().rsplit("@", 1)
        if not any(("@" in r and address.lower() == r) or
                   ("@" not in r and domain == r) for r in rules):
            raise ValueError("Recipient not in CONVEYOR_OUTBOUND_ALLOWLIST")


def repo_allowed(settings: Any, repo: str) -> bool:
    """Only an exact owner/repo allowlist entry authorizes a GitHub destination."""
    raw = str(getattr(settings, "outbound_allowlist", "") or "").strip()
    return not raw or repo.lower() in (entry.strip().lower() for entry in raw.split(","))


def repo_editable(settings: Any, proposed: str) -> bool:
    """Allow repo editing only if there is an explicit alternative destination."""
    raw = str(getattr(settings, "outbound_allowlist", "") or "")
    return any(REPO.fullmatch(e.strip()) and ".." not in e and
               e.strip().lower() != proposed.lower() for e in raw.split(","))


def canonical_json(payload: dict[str, str]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(payload: dict[str, str]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def parse(settings: Any, tool: str, arg: str, *,
          outbound: Callable[[Any, str], bool]) -> dict[str, str]:
    """The checked draft fields of a tool call, or ValueError."""
    if tool == "email.send":
        if arg.lstrip().startswith("{"):
            try:
                payload = json.loads(arg)
            except (ValueError, TypeError) as exc:
                raise ValueError("Invalid email JSON") from exc
        else:
            parts = arg.split("|", 2)
            if len(parts) != 3:
                raise ValueError("Email format: to | subject | body")
            payload = dict(to=parts[0].strip(), cc="", bcc="", subject=parts[1].strip(), body=parts[2].strip())
        if isinstance(payload, dict):
            payload = {**{"cc": "", "bcc": ""}, **payload}
        return validate(settings, tool, payload, outbound=outbound)
    if tool == "github.create_issue":
        parts = arg.split("|", 1)
        return validate(settings, tool, dict(
            repo=str(settings.github_default_repo), title=parts[0].strip(),
            body=parts[1].strip() if len(parts) > 1 else "",
        ), outbound=outbound)
    if tool == "github.comment":
        parts = arg.split("|", 1)
        if len(parts) != 2:
            raise ValueError("Comment format: number | body")
        return validate(settings, tool, dict(repo=str(settings.github_default_repo),
                                              number=parts[0].strip(), body=parts[1].strip()),
                        outbound=outbound)
    if tool.startswith("mcp.") and outbound(settings, tool):
        try:
            obj = json.loads(arg)
        except ValueError as exc:
            raise ValueError("Outbound MCP input must be JSON") from exc
        if not isinstance(obj, dict):
            raise ValueError("Outbound MCP input must be a JSON object")
        return validate(settings, tool, {"payload": json.dumps(obj, ensure_ascii=False)},
                        outbound=outbound)
    raise ValueError("Tool is not an outbound draft tool")


def validate(settings: Any, tool: str, payload: Any, *,
             outbound: Callable[[Any, str], bool]) -> dict[str, str]:
    """The draft fields if every rule allows them, or ValueError."""
    if not isinstance(payload, dict) or any(not isinstance(v, str) for v in payload.values()):
        raise ValueError("Draft fields must be strings")
    keys = {
        "email.send": {"to", "cc", "bcc", "subject", "body"},
        "github.comment": {"repo", "number", "body"},
        "github.create_issue": {"repo", "title", "body"},
    }.get(tool, {"payload"} if tool.startswith("mcp.") and outbound(settings, tool) else set())
    if set(payload) != keys:
        raise ValueError("Draft fields changed; reload")
    if any(len(v) > MAX_JSON or "\x00" in v for v in payload.values()):
        raise ValueError("Draft field too large or contains NUL")
    if redact_text(canonical_json(payload)) != canonical_json(payload):
        raise ValueError("Secret detected in draft")
    if tool == "email.send":
        to = recipients_of(payload["to"], required=True)
        cc = recipients_of(payload["cc"])
        bcc = recipients_of(payload["bcc"])
        subject = payload["subject"]
        if (not subject.strip() or len(subject) > 200 or
                any(c in subject for c in "\r\n") or
                any(ord(c) < 32 for c in subject)):
            raise ValueError("Invalid subject header")
        if len(payload["body"]) > MAX_BODY:
            raise ValueError("Email body exceeds 20000 characters")
        check_allowlist(settings, to + cc + bcc)
    elif tool in ("github.comment", "github.create_issue"):
        if not REPO.fullmatch(payload["repo"]) or ".." in payload["repo"]:
            raise ValueError("Invalid repo")
        if not repo_allowed(settings, payload["repo"]):
            raise ValueError("GitHub repo not in CONVEYOR_OUTBOUND_ALLOWLIST")
        if len(payload["body"]) > MAX_BODY:
            raise ValueError("GitHub body exceeds 20000 characters")
        if tool == "github.comment":
            if not payload["number"].isdigit() or int(payload["number"]) <= 0:
                raise ValueError("Invalid issue/PR number")
            if not payload["body"].strip():
                raise ValueError("Comment body cannot be empty")
        else:
            title = payload["title"]
            if (not title.strip() or len(title) > 200 or
                    any(unicodedata.category(char) == "Cc" for char in title)):
                raise ValueError("Issue title must be 1-200 chars without control characters")
    elif tool.startswith("mcp."):
        try:
            obj = json.loads(payload["payload"])
        except ValueError as exc:
            raise ValueError("Invalid MCP JSON") from exc
        if not isinstance(obj, dict) or len(payload["payload"]) > MAX_JSON:
            raise ValueError("Invalid MCP JSON object")
        # A defined allowlist must fail closed for unknown outbound destinations.
        addresses: list[str] = []
        for k in ("to", "cc", "bcc"):
            if k in obj:
                addresses.extend(recipients_of(obj[k], required=k == "to"))
        if getattr(settings, "outbound_allowlist", ""):
            check_allowlist(settings, addresses)
    else:
        raise ValueError("Unsupported outbound tool")
    return dict(payload)
