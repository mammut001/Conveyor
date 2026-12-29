"""Approvals and approval-inbox routes for the Web Console."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any


def _get_approvals(handler: Any) -> None:
    handler._json(HTTPStatus.OK, {"approvals": handler.server.control.list_approvals()})


def _get_approval_inbox(handler: Any) -> None:
    settings = handler._runtime_settings()
    if not getattr(settings, "approval_inbox_enabled", False):
        handler._feature_off("approval_inbox_disabled")
        return
    from conveyor.channels import approval_inbox
    items = approval_inbox.list_items(settings, handler.server.control)
    counts = {
        "total": len(items),
        "chat": sum(1 for it in items if it.get("source") == "chat"),
        "routine": sum(1 for it in items if it.get("source") == "routine"),
        "webhook": sum(1 for it in items if it.get("source") == "webhook"),
        "job": sum(1 for it in items if it.get("source") == "job"),
    }
    if getattr(settings, "approval_relay_enabled", False):
        counts["telegram"] = sum(1 for it in items if it.get("origin_channel") == "telegram" or it.get("source") == "telegram")
        counts["feishu"] = sum(1 for it in items if it.get("origin_channel") == "feishu" or it.get("source") == "feishu")
    handler._json(HTTPStatus.OK, {"items": items, "counts": counts})


def _post_approval_decide(handler: Any, parts: list[str], body: Any) -> None:
    approval_id = parts[2]
    is_approve = (parts[3] == "approve")
    from conveyor.core.tool_confirm import get_pending
    from conveyor.channels import outbound_draft_cards as cards
    if getattr(handler.server.control, "settings", None) is not None and cards.is_draft_token(handler.server.control.settings, approval_id):
        handler._json(HTTPStatus.CONFLICT, {"error": "Use outbound draft Send / Deny endpoint"})
        return
    pending = get_pending(approval_id)
    if pending is not None:
        if pending.channel != "web":
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        settings = handler._runtime_settings()
        if is_approve:
            from conveyor.browser.browser_g3_kill import refusal
            reason = refusal(settings, pending.tool_name)
            if reason:
                handler._json(HTTPStatus.CONFLICT, {"error": reason})
                return
            # Same optimistic check as /api/approval-inbox: when the
            # client says what it showed, refuse if the action changed.
            expected_arg = body.get("expected_arg") if isinstance(body, dict) else None
            if expected_arg is not None:
                from conveyor.core.redaction import redact_text as _redact
                if expected_arg not in (pending.arg, _redact(pending.arg)):
                    handler._json(HTTPStatus.CONFLICT, {"error": "approval changed, reload"})
                    return
        from conveyor.web.web_chat import decide_tool_approval
        result = handler._await(decide_tool_approval(pending, is_approve, settings), timeout=120)
        handler._json(HTTPStatus.OK, result)
        return
    result = handler._await(handler.server.control.decide_approval(parts[2], is_approve), timeout=120)
    handler._json(HTTPStatus.OK if result else HTTPStatus.NOT_FOUND, result or {"error": "not found"})


def _post_inbox_draft(handler: Any, parts: list[str], body: Any) -> None:
    settings = handler.server.control.settings
    if not (getattr(settings, "approval_inbox_enabled", False) and getattr(settings, "draft_cards_enabled", False)):
        handler._json(HTTPStatus.CONFLICT, {"error": "Draft cards disabled"})
        return
    from conveyor.channels import outbound_draft_cards as cards
    try:
        outcome = handler._await(cards.submit(
            settings, parts[2], expected_hash=body.get("expected_hash", ""),
            draft=body.get("draft"), decision=body.get("decision", "send"),
        ), timeout=120)
    except KeyError:
        handler._json(HTTPStatus.NOT_FOUND, {"error": "Draft not found"})
        return
    except ValueError as exc:
        handler._json(HTTPStatus.CONFLICT, {"error": str(exc)})
        return
    handler._json(HTTPStatus.OK, outcome)
    return


def _decide_inbox_pending(handler: Any, settings: Any, approval_id: str, is_approve: bool, body: Any) -> bool:
    from conveyor.core.tool_confirm import get_pending
    pending = get_pending(approval_id)
    if pending is not None:
        if pending.channel != "web":
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return True
        if is_approve:
            from conveyor.browser.browser_g3_kill import refusal
            reason = refusal(settings, pending.tool_name)
            if reason:
                handler._json(HTTPStatus.CONFLICT, {"error": reason})
                return True
            if pending.tool_name == "browser.g3_dispatch":
                from conveyor.browser.browser_g3_approval_gate import matches as g3_matches
                if not g3_matches(settings, pending.arg, body.get("expected_hash")):
                    handler._json(HTTPStatus.CONFLICT, {"error": "G3 preview hash expired or changed; reload"})
                    return True
            draft = body.get("draft") if isinstance(body, dict) else None
            expected_arg = body.get("expected_arg") if isinstance(body, dict) else None
            # Optimistic check against what the operator saw. The list shows the
            # redacted arg, so the redacted form of the current arg also matches.
            from conveyor.core.redaction import redact_text as _redact
            if expected_arg is not None and expected_arg not in (pending.arg, _redact(pending.arg)):
                handler._json(HTTPStatus.CONFLICT, {"error": "draft changed, reload"})
                return True
            if draft is not None:
                from conveyor.channels import approval_inbox
                try:
                    pending = approval_inbox.edit_pending(settings, approval_id, draft)
                except KeyError:
                    handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return True
                except (ValueError, PermissionError) as exc:
                    handler._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return True
            from conveyor.web.web_chat import decide_tool_approval
            result = handler._await(decide_tool_approval(pending, True, settings), timeout=120)
            if result.get("status") == "expired":
                handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return True
            handler._json(HTTPStatus.OK, result)
            return True
        else:
            from conveyor.web.web_chat import decide_tool_approval
            result = handler._await(decide_tool_approval(pending, False, settings), timeout=120)
            if result.get("status") == "expired":
                handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return True
            handler._json(HTTPStatus.OK, result)
            return True
    return False


def _decide_inbox_relay(handler: Any, settings: Any, approval_id: str, is_approve: bool, body: Any) -> bool:
    # Not a pending tool action; check if it is a relay approval
    if getattr(settings, "approval_relay_enabled", False):
        from conveyor.channels import approval_relay
        relay_row = approval_relay.get_relay_row(settings, approval_id)
        if relay_row is not None:
            if is_approve:
                from conveyor.browser.browser_g3_kill import refusal
                reason = refusal(settings, relay_row.get("tool_name") or "")
                if reason:
                    handler._json(HTTPStatus.CONFLICT, {"error": reason})
                    return True
            if is_approve and relay_row.get("tool_name") == "browser.g3_dispatch":
                from conveyor.browser.browser_g3_approval_gate import matches as g3_matches
                if not g3_matches(settings, relay_row.get("arg_preview") or "",
                                  body.get("expected_hash")):
                    handler._json(HTTPStatus.CONFLICT, {"error": "G3 preview hash expired or changed; reload"})
                    return True
            if isinstance(body, dict) and "draft" in body and body.get("draft") is not None:
                handler._json(HTTPStatus.BAD_REQUEST, {"error": "relay items cannot be edited from web console"})
                return True
            from conveyor.web.approval_relay_consumer import lane_busy_text
            busy = lane_busy_text(settings, relay_row.get("tool_name") or "") if is_approve else ""
            if busy:
                # Nothing ran and the row stays pending, so a later approve can still run it.
                handler._json(HTTPStatus.OK, {
                    "id": approval_id,
                    "kind": "relay",
                    "status": "lane_busy",
                    "result": busy,
                    "executed": False,
                })
                return True
            outcome = approval_relay.decide(
                settings,
                approval_id,
                approve=is_approve,
                via="web",
                decided_by="web",
            )
            if outcome == "won":
                status_val = "accepted" if is_approve else "rejected"
                executed = True
            elif outcome == "already_decided":
                status_val = "already_decided"
                executed = False
            elif outcome == "expired":
                status_val = "expired"
                executed = False
            else:
                status_val = outcome
                executed = False
            handler._json(HTTPStatus.OK, {
                "id": approval_id,
                "kind": "relay",
                "status": status_val,
                "result": "",
                "executed": executed,
            })
            return True
    return False


def _decide_inbox_job(handler: Any, approval_id: str, is_approve: bool, body: Any) -> None:
    # Not a pending tool action; check job approval
    if is_approve:
        if isinstance(body, dict) and "draft" in body and body.get("draft") is not None:
            handler._json(HTTPStatus.BAD_REQUEST, {"error": "job approvals do not support drafts"})
            return
        result = handler._await(handler.server.control.decide_approval(approval_id, True), timeout=120)
        if result is None or result.get("status") == "expired":
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        handler._json(HTTPStatus.OK, result)
        return
    else:
        result = handler._await(handler.server.control.decide_approval(approval_id, False), timeout=120)
        if result is None or result.get("status") == "expired":
            handler._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        handler._json(HTTPStatus.OK, result)
        return


def _post_inbox_decide(handler: Any, parts: list[str], body: Any) -> None:
    approval_id = parts[2]
    is_approve = (parts[3] == "approve")
    settings = handler._runtime_settings()
    if not getattr(settings, "approval_inbox_enabled", False):
        handler._feature_off("approval_inbox_disabled")
        return

    from conveyor.channels import outbound_draft_cards as cards
    if getattr(handler.server.control, "settings", None) is not None and cards.is_draft_token(handler.server.control.settings, approval_id):
        handler._json(HTTPStatus.CONFLICT, {"error": "Use outbound draft Send / Deny endpoint"})
        return
    if _decide_inbox_pending(handler, settings, approval_id, is_approve, body):
        return
    if _decide_inbox_relay(handler, settings, approval_id, is_approve, body):
        return
    _decide_inbox_job(handler, approval_id, is_approve, body)


def handle_get(handler: Any, path: str) -> bool:
    if path == "/api/approvals":
        _get_approvals(handler)
        return True
    if path == "/api/approval-inbox":
        _get_approval_inbox(handler)
        return True
    return False


def handle_post(handler: Any, parts: list[str], body: Any) -> bool:
    if len(parts) == 4 and parts[:2] == ["api", "approvals"] and parts[3] in ("approve", "reject"):
        _post_approval_decide(handler, parts, body)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "approval-inbox"] and parts[3] == "draft":
        _post_inbox_draft(handler, parts, body)
        return True
    if len(parts) == 4 and parts[:2] == ["api", "approval-inbox"] and parts[3] in ("approve", "reject"):
        _post_inbox_decide(handler, parts, body)
        return True
    return False
