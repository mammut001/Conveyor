"""Pure rules that turn how a spawned executor ended into a status and error text."""

from __future__ import annotations

from typing import Any

from .models import reason_or


def _format_output_limit_error(limit_info: dict[str, Any], byte_cap: int) -> str:
    stream = str(limit_info.get("stream") or "output")
    kind = str(limit_info.get("limit_kind") or "output")
    limit_bytes = int(limit_info.get("limit_bytes") or byte_cap)
    if kind == "raw":
        return f"{stream} exceeded raw output byte limit ({limit_bytes} bytes); process group killed"
    if kind == "retained":
        return f"{stream} exceeded retained output byte limit ({limit_bytes} bytes); process group killed"
    if kind == "line":
        return f"{stream} line exceeded output byte limit ({limit_bytes} bytes); process group killed"
    return f"{stream} exceeded output byte limit ({limit_bytes} bytes); process group killed"


def reap_failure(
    *,
    cancelled: bool,
    cancel_reason: str | None,
    timed_out: bool,
    timeout_seconds: Any,
    limit_info: dict[str, Any],
    byte_cap: int,
    lingering_descendant: bool,
) -> tuple[str, str, dict[str, Any]]:
    """Status, error text and metadata when the process group could not be proven dead."""
    status = "cancelled" if cancelled else ("timeout" if timed_out else "failed")
    cleanup_diag = (
        "process group could not be proven dead"
        if cancelled
        else "process group could not be proven dead after termination; writer lock preserved"
    )
    if cancelled:
        primary_reason = cancel_reason or "cancel"
        if not primary_reason.lower().startswith("cancel"):
            primary_reason = f"cancel ({primary_reason})"
        error = f"{primary_reason}: {cleanup_diag}"
    elif timed_out:
        primary_reason = f"timed out after {timeout_seconds}s; process group killed"
        error = f"{primary_reason}; {cleanup_diag}"
    elif limit_info.get("exceeded"):
        primary_reason = _format_output_limit_error(limit_info, byte_cap)
        error = f"{primary_reason}; {cleanup_diag}"
    elif lingering_descendant:
        primary_reason = (
            "executor leader exited while descendant process remained alive in process group"
        )
        error = f"{primary_reason}; {cleanup_diag}"
    else:
        error = cleanup_diag
    metadata = {"error_kind": "executor_timeout"} if timed_out else {}
    return status, error, metadata


def classify_outcome(
    *,
    cancelled: bool,
    cancel_reason: str | None,
    timed_out: bool,
    timeout_seconds: Any,
    limit_info: dict[str, Any],
    byte_cap: int,
    state_read_error: Exception | None,
    state_read_grace_seconds: float,
    lingering_descendant: bool,
    parse_error_msg: str,
    return_code: int | None,
    stdout_text: str,
    stderr_text: str,
    result_text: str,
    meta: dict[str, Any],
    meta_error: str,
    allow_empty_output: bool,
) -> tuple[bool, str, str]:
    """Return (success, status, error_text); sets meta["error_kind"] where it applies.

    parse_error_msg is non-empty only when the output parser raised.
    """
    success = False
    if cancelled:
        status = "cancelled"
        error_text = reason_or(cancel_reason or "cancel requested")
    elif timed_out:
        status = "timeout"
        error_text = reason_or(f"timed out after {timeout_seconds}s; process group killed")
        meta["error_kind"] = "executor_timeout"
    elif limit_info["exceeded"]:
        status = "failed"
        error_text = reason_or(_format_output_limit_error(limit_info, byte_cap))
        meta["error_kind"] = "runtime_error"
    elif state_read_error is not None:
        status = "failed"
        error_text = reason_or(
            f"could not read the task state for over {state_read_grace_seconds:g}s; "
            f"process group killed: {state_read_error}"
        )
        meta["error_kind"] = "runtime_error"
    elif lingering_descendant:
        status = "failed"
        error_text = reason_or(
            "executor leader exited while descendant process remained alive in process group"
        )
        meta["error_kind"] = "runtime_error"
    elif parse_error_msg:
        status = "failed"
        error_text = reason_or(parse_error_msg)
    else:
        status = "finished" if return_code == 0 else "failed"
        success = return_code == 0
        if return_code == 0:
            error_text = ""
        else:
            stderr_clean = stderr_text.strip()
            stdout_tail = ""
            if not stderr_clean and stdout_text.strip():
                non_json = [ln.strip() for ln in stdout_text.splitlines() if ln.strip() and not ln.strip().startswith("{")]
                if non_json:
                    stdout_tail = " | ".join(non_json[-3:])
            if meta_error and meta_error not in (
                "missing final result envelope",
                "missing unambiguous final pi result",
            ):
                if stderr_clean and meta_error not in stderr_clean:
                    error_text = reason_or(f"{meta_error} | {stderr_clean}")
                else:
                    error_text = reason_or(meta_error)
            else:
                error_text = reason_or(stderr_clean or stdout_tail or meta_error or f"exit code {return_code}")

    if success and meta.get("is_error"):
        success = False
        status = "failed"
        error_text = reason_or(meta_error or result_text or stderr_text.strip() or "executor reported error")
    if success and not allow_empty_output and not result_text.strip():
        success = False
        status = "failed"
        error_text = reason_or("executor produced no result text")
    return success, status, error_text
