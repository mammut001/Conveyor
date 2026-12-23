"""Table tests for the pure outcome rules used by _spawn_cli."""

from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from conveyor.agents.supervisor.runtime.spawn_outcome import (
    _format_output_limit_error,
    classify_outcome,
    reap_failure,
)

LINGER = "executor leader exited while descendant process remained alive in process group"


def classify(**overrides):
    args = dict(
        cancelled=False,
        cancel_reason=None,
        timed_out=False,
        timeout_seconds=30,
        limit_info={"exceeded": False},
        byte_cap=1000,
        state_read_error=None,
        state_read_grace_seconds=60.0,
        lingering_descendant=False,
        parse_error_msg="",
        return_code=0,
        stdout_text="",
        stderr_text="",
        result_text="done",
        meta={},
        meta_error="",
        allow_empty_output=False,
    )
    args.update(overrides)
    return classify_outcome(**args), args["meta"]


def reap(**overrides):
    args = dict(
        cancelled=False,
        cancel_reason=None,
        timed_out=False,
        timeout_seconds=30,
        limit_info={"exceeded": False},
        byte_cap=1000,
        lingering_descendant=False,
    )
    args.update(overrides)
    return reap_failure(**args)


class ClassifyOutcomeTests(unittest.TestCase):
    def test_branches(self) -> None:
        raw_limit = {"exceeded": True, "stream": "stdout", "limit_kind": "raw", "limit_bytes": 50}
        cases = [
            ("success", {}, (True, "finished", ""), None),
            ("cancelled", {"cancelled": True, "cancel_reason": "stop it"}, (False, "cancelled", "stop it"), None),
            ("cancelled default reason", {"cancelled": True}, (False, "cancelled", "cancel requested"), None),
            (
                "timed out",
                {"timed_out": True, "timeout_seconds": 5},
                (False, "timeout", "timed out after 5s; process group killed"),
                "executor_timeout",
            ),
            (
                "limit exceeded",
                {"limit_info": raw_limit},
                (False, "failed", "stdout exceeded raw output byte limit (50 bytes); process group killed"),
                "runtime_error",
            ),
            (
                "state unreadable",
                {"state_read_error": sqlite3.OperationalError("disk I/O error"), "state_read_grace_seconds": 2.5},
                (
                    False,
                    "failed",
                    "could not read the task state for over 2.5s; process group killed: disk I/O error",
                ),
                "runtime_error",
            ),
            ("lingering child", {"lingering_descendant": True}, (False, "failed", LINGER), "runtime_error"),
            (
                "parser error",
                {"parse_error_msg": "output parser failed: boom"},
                (False, "failed", "output parser failed: boom"),
                None,
            ),
            ("non-zero exit", {"return_code": 3}, (False, "failed", "exit code 3"), None),
            ("no exit code", {"return_code": None}, (False, "failed", "exit code None"), None),
        ]
        for name, overrides, expected, error_kind in cases:
            with self.subTest(name):
                result, meta = classify(**overrides)
                self.assertEqual(result, expected)
                self.assertEqual(meta.get("error_kind"), error_kind)

    def test_check_order(self) -> None:
        raw_limit = {"exceeded": True, "stream": "stderr", "limit_kind": "line", "limit_bytes": 9}
        cases = [
            (
                "cancelled beats timed out",
                {"cancelled": True, "cancel_reason": "user", "timed_out": True},
                (False, "cancelled", "user"),
                None,
            ),
            (
                "timed out beats limit",
                {"timed_out": True, "limit_info": raw_limit},
                (False, "timeout", "timed out after 30s; process group killed"),
                "executor_timeout",
            ),
            (
                "limit beats exit code 0",
                {"limit_info": raw_limit, "return_code": 0},
                (False, "failed", "stderr line exceeded output byte limit (9 bytes); process group killed"),
                "runtime_error",
            ),
            (
                "limit beats state read error",
                {"limit_info": raw_limit, "state_read_error": sqlite3.Error("x")},
                (False, "failed", "stderr line exceeded output byte limit (9 bytes); process group killed"),
                "runtime_error",
            ),
            (
                "state read error beats lingering child",
                {"state_read_error": sqlite3.Error("x"), "lingering_descendant": True},
                (
                    False,
                    "failed",
                    "could not read the task state for over 60s; process group killed: x",
                ),
                "runtime_error",
            ),
            (
                "lingering child beats parser error",
                {"lingering_descendant": True, "parse_error_msg": "output parser failed: boom"},
                (False, "failed", LINGER),
                "runtime_error",
            ),
            (
                "parser error beats exit code 0",
                {"parse_error_msg": "output parser failed: boom", "return_code": 0},
                (False, "failed", "output parser failed: boom"),
                None,
            ),
        ]
        for name, overrides, expected, error_kind in cases:
            with self.subTest(name):
                result, meta = classify(**overrides)
                self.assertEqual(result, expected)
                self.assertEqual(meta.get("error_kind"), error_kind)

    def test_exit_code_zero_overrides(self) -> None:
        cases = [
            (
                "is_error with meta error",
                {"meta": {"is_error": True}, "meta_error": "model refused", "result_text": "text"},
                (False, "failed", "model refused"),
            ),
            (
                "is_error falls back to result text",
                {"meta": {"is_error": True}, "result_text": "partial text"},
                (False, "failed", "partial text"),
            ),
            (
                "is_error falls back to stderr",
                {"meta": {"is_error": True}, "result_text": "", "stderr_text": " warn \n"},
                (False, "failed", "warn"),
            ),
            (
                "is_error with nothing else",
                {"meta": {"is_error": True}, "result_text": ""},
                (False, "failed", "executor reported error"),
            ),
            (
                "empty output rejected",
                {"result_text": "  \n", "allow_empty_output": False},
                (False, "failed", "executor produced no result text"),
            ),
            ("empty output allowed", {"result_text": "  \n", "allow_empty_output": True}, (True, "finished", "")),
            (
                "is_error wins over empty output",
                {"meta": {"is_error": True}, "result_text": "", "meta_error": "bad"},
                (False, "failed", "bad"),
            ),
        ]
        for name, overrides, expected in cases:
            with self.subTest(name):
                result, _ = classify(**overrides)
                self.assertEqual(result, expected)

    def test_overrides_do_not_touch_aborted_outcomes(self) -> None:
        result, _ = classify(
            cancelled=True,
            cancel_reason="user",
            result_text="",
            meta={"is_error": True, "subtype": "aborted"},
        )
        self.assertEqual(result, (False, "cancelled", "user"))

    def test_non_zero_exit_error_text(self) -> None:
        cases = [
            ("stderr only", {"stderr_text": " crashed \n"}, "crashed"),
            (
                "non-JSON stdout only, last three lines",
                {"stdout_text": 'one\n{"json": 1}\ntwo\n\nthree\nfour\n'},
                "two | three | four",
            ),
            ("JSON-only stdout", {"stdout_text": '{"json": 1}\n'}, "exit code 1"),
            ("meta error only", {"meta_error": "model refused"}, "model refused"),
            (
                "meta error and stderr",
                {"meta_error": "model refused", "stderr_text": "crashed"},
                "model refused | crashed",
            ),
            (
                "meta error already in stderr",
                {"meta_error": "model refused", "stderr_text": "fatal: model refused by server"},
                "model refused",
            ),
            (
                "generic meta error yields to stderr",
                {"meta_error": "missing final result envelope", "stderr_text": "crashed"},
                "crashed",
            ),
            (
                "generic meta error alone",
                {"meta_error": "missing unambiguous final pi result"},
                "missing unambiguous final pi result",
            ),
            (
                "stderr wins over stdout",
                {"stderr_text": "crashed", "stdout_text": "plain line"},
                "crashed",
            ),
        ]
        for name, overrides, expected in cases:
            with self.subTest(name):
                (success, status, error_text), _ = classify(return_code=1, **overrides)
                self.assertEqual((success, status, error_text), (False, "failed", expected))

    def test_error_text_is_redacted_and_truncated(self) -> None:
        (_, _, error_text), _ = classify(return_code=1, stderr_text="x" * 2000)
        self.assertLess(len(error_text), 600)


class ReapFailureTests(unittest.TestCase):
    def test_branches(self) -> None:
        limit = {"exceeded": True, "stream": "stdout", "limit_kind": "retained", "limit_bytes": 7}
        limit_text = "stdout exceeded retained output byte limit (7 bytes); process group killed"
        dead = "process group could not be proven dead"
        dead_after = "process group could not be proven dead after termination; writer lock preserved"
        cases = [
            (
                "cancelled with cancel reason",
                {"cancelled": True, "cancel_reason": "Cancelled by operator"},
                ("cancelled", f"Cancelled by operator: {dead}", {}),
            ),
            (
                "cancelled with other reason",
                {"cancelled": True, "cancel_reason": "shutdown"},
                ("cancelled", f"cancel (shutdown): {dead}", {}),
            ),
            ("cancelled without reason", {"cancelled": True}, ("cancelled", f"cancel: {dead}", {})),
            (
                "cancelled and timed out",
                {"cancelled": True, "timed_out": True},
                ("cancelled", f"cancel: {dead}", {"error_kind": "executor_timeout"}),
            ),
            (
                "timeout",
                {"timed_out": True, "timeout_seconds": 5},
                (
                    "timeout",
                    f"timed out after 5s; process group killed; {dead_after}",
                    {"error_kind": "executor_timeout"},
                ),
            ),
            ("limit", {"limit_info": limit}, ("failed", f"{limit_text}; {dead_after}", {})),
            ("lingering child", {"lingering_descendant": True}, ("failed", f"{LINGER}; {dead_after}", {})),
            ("none of them", {}, ("failed", dead_after, {})),
        ]
        for name, overrides, expected in cases:
            with self.subTest(name):
                self.assertEqual(reap(**overrides), expected)

    def test_timeout_beats_limit_and_lingering_child(self) -> None:
        status, error, metadata = reap(
            timed_out=True,
            limit_info={"exceeded": True},
            lingering_descendant=True,
        )
        self.assertEqual(status, "timeout")
        self.assertTrue(error.startswith("timed out after 30s"))
        self.assertEqual(metadata, {"error_kind": "executor_timeout"})


class FormatOutputLimitErrorTests(unittest.TestCase):
    def test_kinds(self) -> None:
        cases = [
            ({"stream": "stdout", "limit_kind": "raw", "limit_bytes": 5}, "stdout exceeded raw output byte limit (5 bytes)"),
            ({"stream": "stdout", "limit_kind": "retained"}, "stdout exceeded retained output byte limit (100 bytes)"),
            ({"stream": "stderr", "limit_kind": "line", "limit_bytes": 5}, "stderr line exceeded output byte limit (5 bytes)"),
            ({}, "output exceeded output byte limit (100 bytes)"),
        ]
        for info, prefix in cases:
            with self.subTest(info):
                self.assertEqual(_format_output_limit_error(info, 100), f"{prefix}; process group killed")


if __name__ == "__main__":
    unittest.main()
