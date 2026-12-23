"""Report commands must not block the event loop.

A builder that waits on a threading.Event still lets another coroutine run
for /health, /diag, /doctor and /deploy_status.
"""
from __future__ import annotations

import asyncio
import threading
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from handlers.commands import _deploy_status, _diag, _doctor, _health
from scripts.harness_common import CheckResult

_HEALTH_SNAPSHOT = {
    "ok": True,
    "latest_job": {"id": "job-1", "state": "completed", "summary": "done"},
    "metrics": {"count": 1, "success_rate": 100, "rate_limit_hits": 0},
    "checks": {},
    "triage": [],
}


class _Port:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, _msg, text: str) -> None:
        self.replies.append(text)


def _settings():
    return SimpleNamespace(conveyor_progress_mode="compact", codex_task_root="/tmp")


def _check(name: str):
    return lambda *_args, **_kwargs: CheckResult(name, True, "OK")


def _checks(name: str):
    return lambda *_args, **_kwargs: [CheckResult(name, True, "OK")]


class CommandHandlersNonblockingTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_yields(self, handler, target: str, builder_result, extra=()):
        entered = threading.Event()
        progressed = threading.Event()
        flags: dict[str, bool] = {}

        def blocking(*_args, **_kwargs):
            entered.set()
            flags["during"] = progressed.wait(0.2)
            return builder_result

        async def other() -> None:
            for _ in range(40):
                if entered.is_set():
                    await asyncio.sleep(0)
                    progressed.set()
                    return
                await asyncio.sleep(0.005)

        port = _Port()
        with ExitStack() as stack:
            stack.enter_context(patch(target, blocking))
            for path, value in extra:
                stack.enter_context(patch(path, value))
            handler_task = asyncio.create_task(
                handler(MagicMock(), port, MagicMock(), _settings(), "")
            )
            await asyncio.wait_for(asyncio.gather(handler_task, other()), timeout=1)
        self.assertTrue(
            flags.get("during"),
            "report builder blocked the event loop",
        )
        self.assertEqual(len(port.replies), 1)
        return port.replies[0]

    async def test_health_yields_while_snapshot_blocks(self) -> None:
        reply = await self._assert_yields(
            _health,
            "handlers.command_groups.host_reports.health_snapshot",
            _HEALTH_SNAPSHOT,
        )
        self.assertIn("Health: ok", reply)

    async def test_diag_yields_while_report_blocks(self) -> None:
        reply = await self._assert_yields(
            _diag,
            "handlers.command_groups.host_reports.diagnostics_report",
            "DIAG_OK",
        )
        self.assertEqual(reply, "DIAG_OK")

    async def test_doctor_yields_while_checks_block(self) -> None:
        prefix = "handlers.command_groups.host_reports."
        reply = await self._assert_yields(
            _doctor,
            prefix + "check_systemd_active",
            CheckResult("systemd", True, "OK"),
            extra=(
                (prefix + "check_workspace", _check("workspace")),
                (prefix + "check_provider_models", _check("provider")),
                (prefix + "check_disk", _check("disk")),
                (prefix + "check_runtime_dirs", _checks("runtime")),
                (prefix + "check_latest_job", _checks("latest")),
            ),
        )
        self.assertIn("[ok] systemd", reply)
        self.assertIn("[ok] workspace", reply)

    async def test_deploy_status_yields_while_report_blocks(self) -> None:
        reply = await self._assert_yields(
            _deploy_status,
            "handlers.command_groups.host_tools._deploy_status_report",
            "DEPLOY_OK",
        )
        self.assertEqual(reply, "DEPLOY_OK")


if __name__ == "__main__":
    unittest.main()
