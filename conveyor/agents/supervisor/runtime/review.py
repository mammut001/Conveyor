from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from .discussion import (
    format_project_notes,
)
from .models import (
    SupervisorStateError,
)
from .reading_guide import (
    _git_diff,
    build_reading_guide,
)
from .snapshot import (
    target_identity,
)
from .store import (
    _canonical_path,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Independent reviewer: strict structured JSON verdict
# ---------------------------------------------------------------------------

REVIEW_INVALID_ISSUES_DEFAULT = "review produced invalid structured evidence"
REVIEW_FORMAT_MAX_RETRIES = 2
REVIEW_FORMAT_FAILED_REASON = "审阅结果的格式三次都不对，这一轮没能完成审阅。"
_REVIEW_FORMAT_REPLY_MAX_CHARS = 4000


def _build_review_format_retry_prompt(
    base_prompt: str,
    *,
    error_message: str,
    previous_reply: str,
) -> str:
    """Append schema-correction instructions and truncated raw reply for a reviewer retry."""
    clipped_reply = str(previous_reply or "")[:_REVIEW_FORMAT_REPLY_MAX_CHARS]
    correction = (
        f"Your previous reply could not be accepted: {error_message}. "
        "Reply again with ONLY the JSON object in the exact schema given above: "
        "exactly the keys passed, target_sha, target_fingerprint, issues, checks, summary; "
        "each check has exactly name, command, passed, output; "
        "no other keys, no text or code fences outside the object."
    )
    if any(term in error_message.lower() for term in ("fenced", "ambiguous", "fence")):
        correction += (
            "\nThis usually means one of two things: three backticks (```) appear inside a string value, "
            "or the JSON object was written more than once. Remove every ``` from inside strings "
            "(write 'code block' instead) and reply with the bare JSON object exactly once (no fence)."
        )
    elif "unexpected keys" in error_message:
        correction += "\nRemove the extra keys named in the error; each check may only have name, command, passed, output (put remarks inside output)."

    if clipped_reply:
        safe_reply = clipped_reply.replace("```", "[3 backticks]")
        correction += f"\n\nPrevious reply (truncated to 4000 chars):\n{safe_reply}"
    return f"{base_prompt}\n\n{correction}"


class ReviewEnvelopeError(SupervisorStateError):
    """Reviewer returned evidence that does not satisfy the schema; accepted
    only as a review failure, never as a pass."""


_FENCED_JSON_RE = re.compile(r"```(?:json|JSON)?[ \t]*\r?\n([\s\S]+?)\r?\n```")
_REVIEW_REQUIRED_KEYS = ("passed", "target_sha", "target_fingerprint", "issues", "checks", "summary")
_REVIEW_CHECK_REQUIRED_KEYS = ("name", "command", "passed", "output")


def _strict_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ReviewEnvelopeError(f"duplicate JSON key in review verdict: {key!r}")
        out[key] = val
    return out


def _reject_json_constant(const: str) -> Any:
    raise ReviewEnvelopeError(f"invalid JSON constant in review verdict: {const!r}")


def _contains_json_object(text: str) -> bool:
    """Return True if ``text`` embeds a non-empty JSON object (e.g. a second verdict)."""
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        pos = text.find("{", idx)
        if pos < 0:
            return False
        try:
            obj, _ = decoder.raw_decode(text, pos)
            if isinstance(obj, dict) and obj:
                return True
        except json.JSONDecodeError:
            pass
        idx = pos + 1


def _echoed_sha_is_different_commit(worktree_path: str, echoed_sha: str, expected_sha: str) -> bool:
    """Return True if ``echoed_sha`` resolves to a different existing commit in the repo."""
    candidate = echoed_sha.strip()
    if not candidate or candidate.startswith("-") or any(ch.isspace() or ch == "\x00" for ch in candidate):
        return False
    canon = _canonical_path(worktree_path)
    if not canon:
        return False
    try:
        cat = subprocess.run(
            ["git", "-C", canon, "cat-file", "-e", f"{candidate}^{{commit}}"],
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if cat.returncode != 0:
        return False
    try:
        rev = subprocess.run(
            ["git", "-C", canon, "rev-parse", "--verify", f"{candidate}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return True
    if rev.returncode != 0:
        return True
    resolved = (rev.stdout or "").strip()
    return resolved.lower() != expected_sha.strip().lower()


def parse_review_verdict(text: str, *,
                         expected_sha: str, expected_fingerprint: str,
                         strict_checks: bool = True,
                         worktree_path: str | None = None) -> dict[str, Any]:
    """Parse and strictly validate the reviewer's structured JSON verdict schema.

    Note: This validates structured schema and target identity fields only;
    actual executed-check runtime provenance is verified separately.
    """
    if not isinstance(expected_sha, str) or not expected_sha.strip() or expected_sha != expected_sha.strip():
        raise ReviewEnvelopeError("expected_sha must be a non-empty string")
    if (
        not isinstance(expected_fingerprint, str)
        or not expected_fingerprint.strip()
        or expected_fingerprint != expected_fingerprint.strip()
    ):
        raise ReviewEnvelopeError("expected_fingerprint must be a non-empty string")
    if not isinstance(text, str):
        raise ReviewEnvelopeError("verdict text must be a string")
    stripped = text.strip()
    if not stripped:
        raise ReviewEnvelopeError("verdict is empty")

    candidate: str | None = None
    if stripped.startswith("{") and "```" not in stripped:
        if not stripped.endswith("}"):
            raise ReviewEnvelopeError("verdict is not a clean JSON object")
        candidate = stripped
    elif "```" in stripped:
        matches = list(_FENCED_JSON_RE.finditer(stripped))
        if len(matches) != 1:
            raise ReviewEnvelopeError("malformed or ambiguous fenced review verdict")
        match = matches[0]
        outside = (stripped[: match.start()] + stripped[match.end() :]).strip()
        # Allow benign reviewer prose (including non-JSON braces like CSS) outside the fence;
        # reject extra code fences and stray JSON objects that make the verdict ambiguous.
        if "```" in outside or _contains_json_object(outside):
            raise ReviewEnvelopeError("ambiguous content outside fenced review verdict")
        inner = match.group(1).strip()
        if not (inner.startswith("{") and inner.endswith("}")):
            raise ReviewEnvelopeError("fenced review verdict must contain a single JSON object")
        candidate = inner
    else:
        raise ReviewEnvelopeError("verdict is not a JSON object")

    try:
        obj = json.loads(
            candidate,
            object_pairs_hook=_strict_json_pairs,
            parse_constant=_reject_json_constant,
        )
    except json.JSONDecodeError as exc:
        raise ReviewEnvelopeError(f"malformed JSON in review verdict: {exc.msg}") from exc

    if type(obj) is not dict:
        raise ReviewEnvelopeError("verdict is not a JSON object")

    missing = [k for k in _REVIEW_REQUIRED_KEYS if k not in obj]
    if missing:
        raise ReviewEnvelopeError(f"missing required keys: {','.join(missing)}")
    extra = sorted(set(obj.keys()) - set(_REVIEW_REQUIRED_KEYS))
    if extra:
        raise ReviewEnvelopeError(f"unexpected keys in review verdict: {','.join(extra)}")

    if type(obj["passed"]) is not bool:
        raise ReviewEnvelopeError("'passed' must be a boolean")

    target_sha = obj["target_sha"]
    if (
        type(target_sha) is not str
        or not target_sha.strip()
        or target_sha != target_sha.strip()
        or target_sha.startswith("-")
        or any(ch.isspace() or ch == "\x00" for ch in target_sha)
    ):
        raise ReviewEnvelopeError("'target_sha' must be a non-empty string")

    target_fp = obj["target_fingerprint"]
    if type(target_fp) is not str or not target_fp.strip():
        raise ReviewEnvelopeError("'target_fingerprint' must be a non-empty string")
    if target_fp != expected_fingerprint:
        raise ReviewEnvelopeError("target_fingerprint mismatch (content changed during review)")

    sha_echo_mismatch = False
    if target_sha != expected_sha:
        if not worktree_path:
            raise ReviewEnvelopeError(f"target_sha mismatch: got {target_sha!r}, expected {expected_sha!r}")
        if _echoed_sha_is_different_commit(worktree_path, target_sha, expected_sha):
            raise ReviewEnvelopeError(
                f"target_sha mismatch (names a different commit): got {target_sha!r}, expected {expected_sha!r}"
            )
        try:
            live_identity = target_identity(worktree_path)
        except SupervisorStateError as exc:
            raise ReviewEnvelopeError(
                f"target_sha mismatch and cannot verify worktree identity: {exc}"
            ) from exc
        if (
            live_identity.get("sha") != expected_sha
            or live_identity.get("fingerprint") != expected_fingerprint
        ):
            raise ReviewEnvelopeError(
                "target_sha mismatch (worktree identity changed during review)"
            )
        sha_echo_mismatch = True

    summary_val = obj["summary"]
    if type(summary_val) is not str or not summary_val.strip():
        raise ReviewEnvelopeError("'summary' must be a non-empty string")

    issues = obj["issues"]
    if type(issues) is not list or any(type(i) is not str or not i.strip() for i in issues):
        raise ReviewEnvelopeError("'issues' must be a list of non-empty strings")

    checks = obj["checks"]
    if type(checks) is not list:
        raise ReviewEnvelopeError("'checks' must be a list")
    for idx, check in enumerate(checks):
        if type(check) is not dict:
            raise ReviewEnvelopeError(f"check[{idx}] must be a JSON object")
        missing_ck = [k for k in _REVIEW_CHECK_REQUIRED_KEYS if k not in check]
        if missing_ck:
            raise ReviewEnvelopeError(f"check[{idx}] missing required keys: {','.join(missing_ck)}")
        extra_ck = sorted(set(check.keys()) - set(_REVIEW_CHECK_REQUIRED_KEYS))
        if extra_ck:
            raise ReviewEnvelopeError(f"check[{idx}] has unexpected keys: {','.join(extra_ck)}")
        if type(check["name"]) is not str or not check["name"].strip():
            raise ReviewEnvelopeError(f"check[{idx}].name must be a non-empty string")
        if type(check["command"]) is not str or not check["command"].strip():
            raise ReviewEnvelopeError(f"check[{idx}].command must be a non-empty string")
        if type(check["passed"]) is not bool:
            raise ReviewEnvelopeError(f"check[{idx}].passed must be a boolean")
        if type(check["output"]) is not str:
            raise ReviewEnvelopeError(f"check[{idx}].output must be a string")

    if obj["passed"]:
        if issues:
            raise ReviewEnvelopeError("pass verdict cannot contain unresolved issues")
        if not checks:
            raise ReviewEnvelopeError("pass verdict requires at least one executed check")
        if strict_checks and any(not check["passed"] for check in checks):
            raise ReviewEnvelopeError("pass verdict with a failed check (invalid evidence)")

    if sha_echo_mismatch:
        obj["sha_echo_mismatch"] = True
        obj["evidence_notes"] = ["sha_echo_mismatch"]

    return obj


def _build_review_evidence_json(
    executed_checks: list[dict[str, Any]],
    reviewer_checks: list[dict[str, Any]],
    parsed: dict[str, Any],
    *,
    expected_sha: str,
) -> str:
    payload: dict[str, Any] = {
        "executed_checks": executed_checks,
        "reviewer_self_reported_checks": reviewer_checks,
    }
    if parsed.get("sha_echo_mismatch"):
        payload["notes"] = ["sha_echo_mismatch"]
        payload["sha_echo_mismatch"] = {
            "echoed_target_sha": parsed.get("target_sha", ""),
            "expected_target_sha": expected_sha,
        }
    return json.dumps(payload, ensure_ascii=False)


def _execution_error_kind(res: ExecutionResult | None) -> str:
    if res is None:
        return ""
    ev = res.evidence if isinstance(res.evidence, dict) else {}
    meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
    kind = str(meta.get("error_kind") or "").strip().lower()
    if kind:
        return kind
    if str(meta.get("stop_reason") or "").strip().lower() == "length":
        return "pi_length"
    if str(meta.get("finished_reason") or "").strip().lower() in ("length", "max_tokens"):
        return "pi_length"
    if str(ev.get("status") or "").strip().lower() == "timeout":
        return "executor_timeout"
    return ""


def _parse_json_prefix(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if not text.startswith("{"):
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def build_reviewer_prompt(*, goal: str, worktree_path: str, base_sha: str, current_sha: str,
                          fingerprint: str, analysis_plan: str,
                          implementer_summary: str, acceptance_criteria: str,
                          validation_results: list[dict[str, Any]] | None = None,
                          discussion_context: str = "",
                          project_notes: str = "",
                          uses_check_script: bool | None = None,
                          today: str | None = None) -> str:
    """Independent reviewer gets actual acceptance criteria, analysis plan,
    the real diff from captured ``base_sha`` through committed + uncommitted
    candidate changes, base SHA, fingerprint, and supervisor-executed operator
    validation results — not just the implementer's own summary."""
    if uses_check_script is None:
        uses_check_script = bool(validation_results) and any(
            isinstance(vc, dict)
            and (vc.get("name") == "check-script" or tuple(vc.get("argv") or ()) == ("sh", "scripts/check.sh"))
            for vc in validation_results
        )
    check_sh_exists = False
    if uses_check_script and worktree_path:
        try:
            check_sh_exists = (Path(worktree_path) / "scripts" / "check.sh").is_file()
        except OSError:
            check_sh_exists = False

    server_date = (today or datetime.now().strftime("%Y-%m-%d")).strip()

    def _reviewer_envelope(sha: str | None = None, fp: str | None = None) -> str:
        target_sha = sha if sha is not None else "<Current SHA>"
        target_fingerprint = fp if fp is not None else "<Target fingerprint>"
        return (
            "When done, reply with ONLY this exact JSON object (no prose outside it):\n"
            "{\n"
            '  "passed": true,\n'
            f'  "target_sha": "{target_sha}",\n'
            f'  "target_fingerprint": "{target_fingerprint}",\n'
            '  "issues": [],\n'
            '  "checks": [{"name": "<non-empty check name>", "command": "<audited validation or inspection check>", "passed": true, "output": "<stdout/stderr or inspection excerpt, or empty string>"}],\n'
            '  "summary": "<non-empty one-paragraph summary>"\n'
            "}\n"
            "Schema rules:\n"
            '- "passed" and each check\'s "passed" must be JSON booleans (true or false).\n'
            '- "target_sha" and "target_fingerprint" must match Current SHA and Target fingerprint exactly.\n'
            '- "summary", check "name", and check "command" must be non-empty strings; check "output" is required and must be a string (may be "").\n'
            '- When "passed" is true: "issues" MUST be [] (no unresolved issues), "checks" MUST be non-empty, and every check MUST have "passed": true.\n'
            '- When "passed" is false: list concrete non-empty failure strings in "issues".\n'
            '- Never write three backticks (```) anywhere inside a string value — not in summary, issues, check names, commands or outputs. Write \'code block\' instead.\n'
            '- Each check object has exactly the four keys name, command, passed, output. Put any extra remark inside output.\n'
        )

    instruction = (
        "You are an INDEPENDENT code reviewer. Verify the implementation ACTUALLY works.\n"
        "Inspect the repository files and candidate diff yourself using read-only file access "
        "(do not create, modify, or delete files, and do not attempt mutation channels).\n"
        "You have strict read-only permissions; any write attempt is a review violation.\n"
        f"Today is {server_date} (server date). Dates written into files must not contradict it.\n"
        "Content-quality rule: Reject this round (`passed: false`) when user-facing text "
        "(README, docs, UI strings, comments meant for users) states things that are false "
        "for this repository (dates, features that do not exist, wrong commands) or exposes "
        "internal infrastructure; list each problem in Chinese in `issues`.\n"
        "Usefulness rule: Reject this round (`passed: false`) if the change does not move "
        "the stated goal forward (e.g. only reformatting) unless the goal asked for it, "
        "and list the reason in Chinese in `issues`.\n"
    )
    if uses_check_script and check_sh_exists:
        instruction += (
            "Check-script validation rule: Inspect `scripts/check.sh`. "
            "Reject this round (`passed: false`) if `scripts/check.sh` is a no-op "
            "(such as only `exit 0`, `true`, or `echo ok`) or does not actually exercise "
            "the project, and state the reason in Chinese in `issues`.\n"
        )
    parts = [instruction, _reviewer_envelope()]

    notes_block = format_project_notes(project_notes)
    if notes_block:
        parts.append(notes_block)

    reading_guide = build_reading_guide(worktree_path, role="reviewer")
    if reading_guide:
        parts.append(reading_guide)

    parts.append(f"Goal: {goal}")
    if acceptance_criteria:
        parts.append(f"Acceptance criteria:\n{acceptance_criteria}")
    if discussion_context:
        parts.append(discussion_context)
    if analysis_plan:
        parts.append(f"Analysis plan:\n{analysis_plan}")
    if implementer_summary:
        parts.append(f"Implementer summary (to verify, not to trust):\n{implementer_summary}")
    parts.extend([
        f"Base SHA: {base_sha}",
        f"Current SHA: {current_sha}",
        f"Target fingerprint: {fingerprint}",
    ])
    if validation_results is not None:
        if validation_results:
            val_lines: list[str] = []
            for vc in validation_results:
                status_lbl = "PASS" if vc.get("passed") else "FAIL"
                val_lines.append(
                    f"- [{status_lbl}] {vc.get('name')} (exit={vc.get('exit_code')}, "
                    f"argv={json.dumps(vc.get('argv') or [])}, execution_id={vc.get('execution_id')}):\n"
                    f"  {vc.get('output') or '(empty output)'}"
                )
            parts.append("Supervisor-executed operator validation evidence:\n" + "\n".join(val_lines))
        else:
            parts.append(
                "Supervisor-executed operator validation evidence:\n"
                "(none configured — audit code changes via read-only file inspection)"
            )
    diff_text = _git_diff(worktree_path, base_sha=base_sha)
    if diff_text:
        parts.append(f"Actual diff (committed + uncommitted candidate) vs base:\n{diff_text}")
    
    parts.append(_reviewer_envelope(current_sha, fingerprint))
    return "\n\n".join(parts)
