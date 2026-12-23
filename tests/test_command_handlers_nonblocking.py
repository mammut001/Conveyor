"""Report commands must not block the event loop.

A builder that waits on a threading.Event still lets another coroutine run
for /health, /diag, /doctor and /deploy_status.
"""
from __future__ import annotations

import asyncio
import contextvars
import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from channel.types import InboundMessage
from handlers.commands import _deploy_status, _diag, _doctor, _health
from handlers.tools.audit import read_audit_tail
from handlers.tools.runner import _invoke_tool
from personal_tools import registry as pt_registry
from personal_tools.base import ToolResult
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


def _personal_settings(tmp: Path):
    return SimpleNamespace(
        codex_memory_root=tmp / "memory",
        codex_workspace_root=tmp / "ws",
        kb_root=str(tmp / "kb"),
        kb_index_path=str(tmp / "kb_index.sqlite"),
        file_search_enabled=True,
        file_search_allowed_roots="",
        file_search_extensions=".txt,.md,.py",
        file_search_max_file_bytes=65536,
        github_token="tok",
        github_default_repo="org/repo",
        github_api_base="https://api.github.com",
        web_fetch_enabled=True,
        web_fetch_timeout_seconds=10,
        web_fetch_max_bytes=65536,
        web_user_agent="Conveyor-Test",
        agent_context_enabled=False,
        agent_allowlist="",
        named_agents_enabled=False,
        egress_taint_enabled=False,
    )


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args) -> bool:
        return False


_CALLER_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("caller_var", default="")

_NON_BLOCKING_TOOLS = (
    "project.progress",
    "nightly.start",
    "nightly.status",
    "nightly.cancel",
    "projects.list",
    "projects.add",
    "projects.use",
    "projects.show",
    "projects.remove",
    "project.status",
    "project.health",
    "project.roadmap",
    "project.next",
    "project.release_checklist",
    "project.brief",
    "browser.read_webpage",
    "browser.browse_site",
    "browser.prepare_submit",
    "browser.login",
    "queue.status",
    "memory.remember",
    "memory.forget",
    "memory.list",
    "memory.search",
    "memory.note",
    "session.search",
    "teammate",
    "teammate.status",
    "teammate.check",
    "teammate.pause",
    "teammate.resume",
    "teammate.pulse",
)


class PersonalToolsNonblockingTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_tool_yields(
        self,
        settings,
        tool_name: str,
        arg: str,
        patches: list[tuple[str, object]],
        entered: threading.Event,
        progressed: threading.Event,
        flags: dict[str, bool],
    ) -> str:
        max_gap = 0.0
        done = False

        async def heartbeat() -> None:
            nonlocal max_gap
            prev = time.monotonic()
            while not done:
                await asyncio.sleep(0.01)
                now = time.monotonic()
                max_gap = max(max_gap, now - prev)
                prev = now
                if entered.is_set() and not progressed.is_set():
                    progressed.set()

        with ExitStack() as stack:
            for target, value in patches:
                stack.enter_context(patch(target, value))
            hb = asyncio.create_task(heartbeat())
            try:
                out = await asyncio.wait_for(
                    pt_registry.execute_personal_tool(
                        settings, tool_name, arg, operator_id="op-1",
                    ),
                    timeout=2.0,
                )
            finally:
                done = True
                await hb
        self.assertTrue(flags.get("during"), f"{tool_name} blocked the event loop")
        self.assertLess(max_gap, 0.2, f"{tool_name} heartbeat gap too large: {max_gap:.3f}s")
        return out

    async def test_github_ci_yields_while_urlopen_blocks(self) -> None:
        entered = threading.Event()
        progressed = threading.Event()
        flags: dict[str, bool] = {}

        def fake_urlopen(req, timeout=15):
            entered.set()
            flags["during"] = progressed.wait(1.0)
            if req.full_url.endswith("/check-runs"):
                return _FakeResponse({"check_runs": []})
            return _FakeResponse({"default_branch": "main"})

        with tempfile.TemporaryDirectory() as tmp:
            out = await self._assert_tool_yields(
                _personal_settings(Path(tmp)),
                "github.ci",
                "",
                [("urllib.request.urlopen", fake_urlopen)],
                entered,
                progressed,
                flags,
            )
        self.assertIn("无 CI 检查", out)

    async def test_web_fetch_yields_while_curl_blocks(self) -> None:
        entered = threading.Event()
        progressed = threading.Event()
        flags: dict[str, bool] = {}

        def fake_run_curl(_argv):
            entered.set()
            flags["during"] = progressed.wait(1.0)
            return 0, "Content-Type: text/plain\r\n\r\nhello world", ""

        with tempfile.TemporaryDirectory() as tmp:
            out = await self._assert_tool_yields(
                _personal_settings(Path(tmp)),
                "web.fetch",
                "https://example.com",
                [
                    ("personal_tools.web_fetch.validate_and_pin", lambda _url: (True, "", [])),
                    ("personal_tools.web_fetch._run_curl", fake_run_curl),
                ],
                entered,
                progressed,
                flags,
            )
        self.assertIn("hello world", out)

    async def test_kb_index_yields_while_hashing_blocks(self) -> None:
        entered = threading.Event()
        progressed = threading.Event()
        flags: dict[str, bool] = {}

        def fake_sha256(_path):
            entered.set()
            flags["during"] = progressed.wait(1.0)
            return "deadbeef"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            (ws / "note.txt").write_text("hello kb", encoding="utf-8")
            out = await self._assert_tool_yields(
                _personal_settings(root),
                "kb.index",
                "",
                [("personal_tools.kb._compute_sha256", fake_sha256)],
                entered,
                progressed,
                flags,
            )
        self.assertIn("新增/更新 1 个文件", out)

    async def test_blocking_executor_inherits_contextvars(self) -> None:
        seen: dict[str, object] = {}
        main_tid = threading.get_ident()

        async def fake_executor(_settings, _arg, **_kw):
            seen["value"] = _CALLER_VAR.get()
            seen["tid"] = threading.get_ident()
            return ToolResult(ok=True, text="CTX_OK")

        token = _CALLER_VAR.set("from-caller")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with patch.dict(pt_registry._PERSONAL_EXECUTORS, {"github.ci": fake_executor}):
                    out = await pt_registry.execute_personal_tool(
                        _personal_settings(Path(tmp)), "github.ci", "", operator_id="op-1",
                    )
        finally:
            _CALLER_VAR.reset(token)

        self.assertEqual(out, "CTX_OK")
        self.assertEqual(seen["value"], "from-caller")
        self.assertNotEqual(seen["tid"], main_tid)

    async def test_blocking_executor_exception_matches_error_and_audit(self) -> None:
        async def boom(_settings, _arg, **_kw):
            raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            settings = _personal_settings(Path(tmp))
            port = _Port()
            msg = InboundMessage(
                channel="telegram",
                operator_id="op-1",
                chat_id="chat-1",
                message_id="m-1",
                text="create issue",
            )
            with patch.dict(pt_registry._PERSONAL_EXECUTORS, {"github.create_issue": boom}):
                await _invoke_tool(msg, port, settings, "github.create_issue", "title")
            expected = "个人工具 github.create_issue 执行失败: RuntimeError"
            self.assertEqual(port.replies, [expected])
            rows = read_audit_tail(settings, 5)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["tool_name"], "github.create_issue")
            self.assertEqual(rows[0]["action"], "executed")
            self.assertEqual(rows[0]["result_preview"], expected)

    async def test_cancel_during_blocking_write_tool_still_audits(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        async def slow_write(_settings, _arg, **_kw):
            entered.set()
            release.wait(1.0)
            return ToolResult(ok=True, text="SENT_OK")

        with tempfile.TemporaryDirectory() as tmp:
            settings = _personal_settings(Path(tmp))
            with patch.dict(pt_registry._PERSONAL_EXECUTORS, {"email.send": slow_write}):
                task = asyncio.create_task(
                    pt_registry.execute_personal_tool(
                        settings,
                        "email.send",
                        "a@example.com | hi | body",
                        operator_id="op-1",
                        channel="telegram",
                        chat_id="chat-1",
                    )
                )
                for _ in range(100):
                    if entered.is_set():
                        break
                    await asyncio.sleep(0.005)
                self.assertTrue(entered.is_set())
                task.cancel()
                asyncio.get_running_loop().call_later(0.02, release.set)
                with self.assertRaises(asyncio.CancelledError):
                    await task
            rows = read_audit_tail(settings, 5)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["tool_name"], "email.send")
            self.assertEqual(rows[0]["action"], "executed")
            self.assertEqual(rows[0]["result_preview"], "SENT_OK")

    async def test_concurrent_kb_index_calls_do_not_interleave(self) -> None:
        counter_lock = threading.Lock()
        active = 0
        max_active = 0

        def slow_sha256(_path):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.05)
                return "samehash"
            finally:
                with counter_lock:
                    active -= 1

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            (ws / "a.txt").write_text("alpha", encoding="utf-8")
            settings = _personal_settings(root)
            with patch("personal_tools.kb._compute_sha256", slow_sha256):
                await asyncio.gather(
                    pt_registry.execute_personal_tool(settings, "kb.index", "", operator_id="op-1"),
                    pt_registry.execute_personal_tool(settings, "kb.index", "", operator_id="op-1"),
                )
        self.assertEqual(max_active, 1)

    def test_async_tools_are_not_marked_blocking(self) -> None:
        pt_registry.register_personal_tools()
        for name in _NON_BLOCKING_TOOLS:
            with self.subTest(tool=name):
                self.assertIn(name, pt_registry.PERSONAL_TOOL_REGISTRY)
                self.assertNotIn(name, pt_registry._BLOCKING_TOOLS)


if __name__ == "__main__":
    unittest.main()
