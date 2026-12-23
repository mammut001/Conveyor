from __future__ import annotations

import json
import logging
from typing import Any, Callable, Iterator, Protocol

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Real subprocess spawn/kill/reap (process-group aware), shared by CLI adapters
# ---------------------------------------------------------------------------

def _parse_claude_stream(stdout: str) -> tuple[str, dict[str, Any]]:
    """claude -p --output-format stream-json: events; final 'result' envelope."""
    result_text, is_error, subtype = "", None, None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "result":
            result_text = str(obj.get("result") or (" ".join(obj.get("result_parts") or []) if obj.get("result_parts") else ""))
            is_error = obj.get("is_error")
            subtype = obj.get("subtype")
    meta = {"is_error": is_error, "subtype": subtype}
    return result_text, meta


_AGY_ERROR_FINISH_REASONS = frozenset({
    "error",
    "interrupted",
    "cancelled",
    "canceled",
    "quota_exceeded",
    "rate_limit",
    "unauthenticated",
    "auth_error",
    "permission_denied",
    "timeout",
    "max_turns",
})


def _extract_agy_error_text(raw_err: Any) -> str:
    if isinstance(raw_err, str):
        return raw_err.strip()
    if isinstance(raw_err, dict):
        msg = (
            raw_err.get("message")
            or raw_err.get("error")
            or raw_err.get("detail")
            or json.dumps(raw_err, ensure_ascii=False)
        )
        return str(msg).strip()
    if raw_err not in (None, False, ""):
        return str(raw_err).strip()
    return ""


def _parse_agy_stream(stdout: str) -> tuple[str, dict[str, Any]]:
    """Parse Antigravity ``agy --print ... --output-format stream-json`` output.

    Authoritative behavior verified against real ``agy`` stream-json logs:
    - Requires a single ``{"event": "result", "result": {...}}`` envelope.
    - Prefers ``result.structured_output`` (serialized cleanly as JSON when non-string)
      over ``result.response``, because ``response`` repeats multi-turn display text.
    - Surfaces ``status != 'SUCCESS'``, ``error``, abnormal ``finished_reason``,
      and top-level ``event == 'error'`` (including quota and auth failures) fail-closed.
    """
    if not isinstance(stdout, str):
        return "", {"is_error": True, "subtype": "missing_result", "error": "missing final result envelope"}
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return "", {"is_error": True, "subtype": "missing_result", "error": "missing final result envelope"}

    result_envelopes: list[dict[str, Any]] = []
    stream_errors: list[str] = []
    malformed_result_line = False

    for raw_line in lines:
        if not raw_line.startswith("{"):
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            if '"result"' in raw_line or '"error"' in raw_line:
                malformed_result_line = True
            continue
        if not isinstance(obj, dict):
            continue
        ev = obj.get("event")
        if ev == "result":
            res_payload = obj.get("result")
            if isinstance(res_payload, dict):
                result_envelopes.append(res_payload)
            else:
                malformed_result_line = True
        elif ev == "error" or obj.get("type") == "error":
            err_txt = _extract_agy_error_text(obj.get("error") or obj.get("message") or obj)
            if err_txt:
                stream_errors.append(err_txt)

    if not result_envelopes:
        if stream_errors:
            return "", {
                "is_error": True,
                "subtype": "stream_error",
                "error": " | ".join(stream_errors),
            }
        if malformed_result_line:
            return "", {
                "is_error": True,
                "subtype": "malformed_result",
                "error": "malformed antigravity result envelope",
            }
        return "", {"is_error": True, "subtype": "missing_result", "error": "missing final result envelope"}

    if len(result_envelopes) > 1:
        return "", {
            "is_error": True,
            "subtype": "ambiguous_result",
            "error": "multiple result envelopes in antigravity stream",
        }

    res = result_envelopes[0]
    status = str(res.get("status") or "").strip()
    finished_reason = str(res.get("finished_reason") or "").strip()
    err_txt = _extract_agy_error_text(res.get("error"))
    conv_id = str(res.get("conversation_id") or "")

    has_error = (
        status.upper() != "SUCCESS"
        or bool(err_txt)
        or (finished_reason and finished_reason.lower() in _AGY_ERROR_FINISH_REASONS)
    )
    if has_error:
        parts: list[str] = []
        if status and status.upper() != "SUCCESS":
            parts.append(f"status={status}")
        if err_txt:
            parts.append(err_txt)
        if finished_reason and finished_reason not in err_txt:
            parts.append(f"finished_reason={finished_reason}")
        for se in stream_errors:
            if se not in err_txt:
                parts.append(se)
        return "", {
            "is_error": True,
            "subtype": finished_reason or status.lower() or "error",
            "status": status,
            "finished_reason": finished_reason,
            "conversation_id": conv_id,
            "error": " | ".join(parts) or "antigravity reported error result",
        }

    used_structured = False
    if "structured_output" in res and res["structured_output"] is not None:
        so = res["structured_output"]
        output_text = so if isinstance(so, str) else json.dumps(so, ensure_ascii=False)
        used_structured = True
    else:
        resp = res.get("response")
        output_text = resp if isinstance(resp, str) else ""

    if not output_text.strip():
        return "", {
            "is_error": True,
            "subtype": "empty_output",
            "status": status,
            "finished_reason": finished_reason,
            "conversation_id": conv_id,
            "error": "antigravity result envelope has empty output",
        }

    return output_text, {
        "is_error": False,
        "subtype": "success",
        "status": status,
        "finished_reason": finished_reason,
        "conversation_id": conv_id,
        "structured_output_used": used_structured,
        "error": "",
    }


def _parse_ndjson_result(stdout: str) -> tuple[str, dict[str, Any]]:
    """Parse CommandCode ``command-code -p --output-format json`` NDJSON output.

    Accepts ONLY a CommandCode ``type == "result"`` envelope:
      - success: ``{"type": "result", "subtype": "success", "finalText": "...", ...}``
      - error:   ``{"type": "result", "subtype": "error", "error": "...", ...}``
    Non-result events (even if carrying ``result``/``finalText`` keys before or
    after the result envelope) are ignored. Missing, malformed, duplicate, or
    error result envelopes fail closed with ``is_error=True`` and preserve the
    actual error reason.
    """
    if not isinstance(stdout, str):
        return "", {"is_error": True, "subtype": "missing_result", "error": "missing final result envelope"}
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return "", {"is_error": True, "subtype": "missing_result", "error": "missing final result envelope"}

    result_envelopes: list[dict[str, Any]] = []
    malformed_result_line = False
    for raw_line in lines:
        if '"result"' not in raw_line and "\\u0072" not in raw_line:
            continue
        if not raw_line.startswith("{"):
            continue
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            malformed_result_line = True
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            result_envelopes.append(obj)

    if not result_envelopes:
        if malformed_result_line:
            return "", {"is_error": True, "subtype": "malformed_result", "error": "malformed final result envelope"}
        return "", {"is_error": True, "subtype": "missing_result", "error": "missing final result envelope"}
    if len(result_envelopes) > 1:
        return "", {
            "is_error": True,
            "subtype": "ambiguous_result",
            "error": "multiple result envelopes in command-code stream",
        }

    final_obj = result_envelopes[0]

    subtype = final_obj.get("subtype")
    raw_err = final_obj.get("error")
    has_err = (
        subtype == "error"
        or final_obj.get("is_error") is True
        or (raw_err not in (None, False, ""))
    )
    if has_err:
        if isinstance(raw_err, str) and raw_err.strip():
            err_msg = raw_err.strip()
        elif isinstance(raw_err, dict):
            err_msg = str(
                raw_err.get("message")
                or raw_err.get("error")
                or json.dumps(raw_err, ensure_ascii=False)
            ).strip()
        elif raw_err not in (None, False, ""):
            err_msg = str(raw_err).strip()
        else:
            err_msg = "command-code reported error result"
        return "", {
            "is_error": True,
            "subtype": subtype if isinstance(subtype, str) and subtype else "error",
            "error": err_msg,
        }

    if subtype != "success":
        return "", {
            "is_error": True,
            "subtype": str(subtype) if subtype is not None else "",
            "error": f"unexpected command-code result subtype: {subtype!r}",
        }

    if "finalText" not in final_obj or not isinstance(final_obj["finalText"], str):
        return "", {
            "is_error": True,
            "subtype": "success",
            "error": "command-code result envelope missing string finalText",
        }
    final_text = final_obj["finalText"]
    if not final_text.strip():
        return "", {
            "is_error": True,
            "subtype": "success",
            "error": "command-code result envelope has empty finalText",
        }
    return final_text, {
        "is_error": False,
        "subtype": "success",
        "error": "",
        "session_id": final_obj.get("sessionId") if isinstance(final_obj.get("sessionId"), str) else "",
        "stop_reason": final_obj.get("stopReason") if isinstance(final_obj.get("stopReason"), str) else "",
    }


_PI_STREAM_DROP_TYPES = frozenset({"message_update", "tool_execution_update"})


def _pi_stdout_line_filter(raw_line: bytes) -> bool:
    """Keep Pi stdout lines needed by ``_parse_pi_stream`` and diagnostics.

    Drops per-token/per-chunk streaming events (``message_update``,
    ``tool_execution_update``) that are not consumed by ``_parse_pi_stream``.
    Non-JSON lines and all other event types (including ``message_end``,
    ``agent_end``, ``tool_execution_start``/``end``, and ``error``) are kept.
    """
    stripped = raw_line.strip()
    if not stripped.startswith(b"{"):
        return True
    try:
        obj = json.loads(stripped)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return True
    if not isinstance(obj, dict):
        return True
    return obj.get("type") not in _PI_STREAM_DROP_TYPES


def _parse_pi_stream(stdout: str) -> tuple[str, dict[str, Any]]:
    """Parse Pi ``-p --mode json`` NDJSON output.

    Reuses runner.pi_agent's event parsing (``PiBackend._parse_pi_event``) and
    per-turn usage (``PiBackend._usage_from_event``) so the Supervisor and the
    Pi worker agree on what a result / error is. Returns the final assistant
    text like ``_parse_ndjson_result``; because Pi has no ``--json-schema`` the
    reviewer's JSON verdict flows through the same ``parse_review_verdict``
    path used for command-code. Usage is summed across assistant turns and
    reported in ``meta['usage']`` when present. A provider error event fails
    closed even when the process exits 0 (Pi exits 0 on rejected requests).
    """
    from runner.pi_agent import PiBackend
    if not isinstance(stdout, str):
        return "", {"is_error": True, "subtype": "missing_result", "error": "missing pi output"}
    final_text = ""
    error_text = ""
    final_events = 0
    final_events = 0
    usage_totals: dict[str, int] = {}
    stop_reason: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_usage = PiBackend._usage_from_event(event)
        if event_usage:
            for key, value in event_usage.items():
                usage_totals[key] = usage_totals.get(key, 0) + value
        parsed = PiBackend._parse_pi_event(event)
        if parsed.error and not error_text:
            error_text = parsed.error
        if event.get("type") == "agent_end":
            final_events += 1
            # Only the last assistant message in the terminal event is final.
            messages = event.get("messages") if isinstance(event.get("messages"), list) else []
            if messages:
                message = messages[-1]
                if isinstance(message, dict):
                    stop_reason = message.get("stopReason")

            # Intermediate message_end text can precede further tool calls.
            if parsed.result:
                final_text = parsed.result
    if error_text:
        err_meta: dict[str, Any] = {
            "is_error": True,
            "subtype": "agent_error",
            "error": error_text,
            "stop_reason": stop_reason,
        }
        if stop_reason == "length":
            err_meta["error_kind"] = "pi_length"
        return "", err_meta
    if final_events != 1 or not final_text.strip():
        miss_meta: dict[str, Any] = {
            "is_error": True,
            "subtype": "missing_result",
            "error": "missing unambiguous final pi result",
            "stop_reason": stop_reason,
        }
        if stop_reason == "length":
            miss_meta["error_kind"] = "pi_length"
        return "", miss_meta
    meta: dict[str, Any] = {"is_error": False, "subtype": "success", "error": "", "stop_reason": stop_reason}
    if usage_totals:
        meta["usage"] = usage_totals
    return final_text, meta
