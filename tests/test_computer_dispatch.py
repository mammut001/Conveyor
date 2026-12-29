"""Dispatch-level gate for natural-language computer use.

Drives handlers.dispatch.dispatch. The desktop loop is stubbed at
run_computer_loop so the test still enters the real tool and its
preflight (blocked keywords and the direct-mode arm gate).
"""
from __future__ import annotations

import importlib
import tempfile
import unittest
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from channel.types import InboundMessage
from conveyor.core.config import Settings
from handlers.dispatch import dispatch
from conveyor.desktop.desktop_computer_requests import save_computer_session
from handlers.intent import computer_chat_budget_seconds, computer_chat_route, route_intent

_loop_mod = importlib.import_module("conveyor.desktop.desktop_computer_loop")

_SAFE = "在电脑上打开文件管理器"
_BLOCKED = "在电脑上打开文件管理器 password"
_ARM = "Direct 模式未启用"


@dataclass
class FakePort:
    replies: list[str] = field(default_factory=list)
    supports_inline_buttons: bool = False
    supports_attachments: bool = False

    async def reply(self, msg: InboundMessage, text: str) -> str:
        self.replies.append(text)
        return "ph"

    async def send_new(self, msg: InboundMessage, text: str) -> str:
        self.replies.append(text)
        return "new"

    async def edit_progress(self, msg: InboundMessage, placeholder_id: str, text: str) -> bool:
        return True

    async def reply_with_buttons(self, msg, text, buttons) -> str:
        self.replies.append(text)
        return "btn"


def _settings(tmp: Path, *, always_direct: bool) -> Settings:
    mem = tmp / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (tmp / "tasks").mkdir(parents=True, exist_ok=True)
    (tmp / "ws").mkdir(parents=True, exist_ok=True)
    return Settings(
        telegram_bot_token="test-token",
        telegram_allowed_user_id=12345,
        codex_workspace_root=tmp / "ws",
        codex_bin="codex",
        codex_task_root=tmp / "tasks",
        codex_model=None,
        codex_timeout_seconds=30,
        telegram_progress_seconds=3,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=mem,
        user_timezone="UTC",
        chat_mode="off",
        conveyor_computer_use_enabled=True,
        conveyor_computer_direct_enabled=True,
        conveyor_computer_always_direct=always_direct,
    )


def _msg(text: str) -> InboundMessage:
    return InboundMessage(
        channel="telegram",
        operator_id="12345",
        chat_id="chat-1",
        message_id="m1",
        text=text,
        chat_type="p2p",
    )


class ComputerDispatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.runner = AsyncMock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    async def _dispatch(self, text: str, *, always_direct: bool):
        port = FakePort()
        settings = _settings(self.root, always_direct=always_direct)
        loop = AsyncMock(return_value={
            "ok": True,
            "status": "done",
            "task_id": "probe",
            "steps_used": 1,
            "summary": "opened",
        })
        with patch.object(_loop_mod, "run_computer_loop", loop):
            await dispatch(_msg(text), port, settings, self.runner)
        return port, loop

    async def test_always_direct_runs_computer_tool(self) -> None:
        port, loop = await self._dispatch(_SAFE, always_direct=True)
        self.assertGreaterEqual(loop.await_count, 1)
        reply = "\n".join(port.replies)
        self.assertNotIn(_ARM, reply)
        self.assertNotIn("/computer_arm", reply)
        self.assertNotIn("确认执行", reply)

    async def test_always_direct_off_stops_at_arm_gate(self) -> None:
        port, loop = await self._dispatch(_SAFE, always_direct=False)
        self.assertEqual(loop.await_count, 0)
        reply = "\n".join(port.replies)
        self.assertIn(_ARM, reply)
        self.assertIn("/computer_arm", reply)

    def test_htop_snapshot_is_not_a_desktop_task(self) -> None:
        htop = route_intent("帮我运行 htop 看看我的vps")
        self.assertEqual(htop.tools, ("htop",))
        desktop = route_intent(_SAFE)
        self.assertEqual(desktop.tools, ("computer.task",))
        still_desktop = route_intent("帮我运行文件管理器")
        self.assertEqual(still_desktop.tools, ("computer.task",))

    def test_web_chat_routes_a_desktop_sentence(self) -> None:
        desktop = computer_chat_route("打开计算器并点 1")
        self.assertIsNotNone(desktop)
        assert desktop is not None
        self.assertEqual(desktop.tools, ("computer.task",))
        self.assertIsNone(computer_chat_route("帮我运行 htop 看看我的vps"))
        self.assertIsNone(computer_chat_route("Hi there"))
        stopped = computer_chat_route("停下")
        self.assertIsNotNone(stopped)
        assert stopped is not None
        self.assertEqual(stopped.tools, ("computer.stop",))
        self.assertEqual(computer_chat_budget_seconds(object(), "打开计算器"), 660.0)
        self.assertIsNone(computer_chat_budget_seconds(object(), "Hi there"))

    def test_short_followup_needs_a_fresh_session(self) -> None:
        settings = _settings(self.root, always_direct=True)
        self.assertIsNone(computer_chat_route("再点等号", settings))
        self.assertIsNone(computer_chat_route("然后再点等号", settings))
        self.assertEqual(route_intent("再点等号").kind, "llm")
        self.assertEqual(route_intent("然后再点等号").kind, "llm")
        save_computer_session(
            settings,
            thread_id="11111111-1111-4111-8111-111111111111",
            task_id="ctsk_old",
            goal="打开计算器",
            status="done",
        )
        routed = computer_chat_route("再点等号", settings)
        self.assertIsNotNone(routed)
        assert routed is not None
        self.assertEqual(routed.tools, ("computer.task",))
        self.assertEqual(routed.arg, "再点等号")
        again = computer_chat_route("然后再点等号", settings)
        self.assertIsNotNone(again)
        assert again is not None
        self.assertEqual(again.tools, ("computer.task",))
        self.assertEqual(again.arg, "然后再点等号")
        typed = computer_chat_route("再输入abc", settings)
        self.assertIsNotNone(typed)
        assert typed is not None
        self.assertEqual(typed.tools, ("computer.task",))
        self.assertIsNone(computer_chat_route("再点 password", settings))
        fresh = computer_chat_route("打开计算器", settings)
        assert fresh is not None
        self.assertEqual(fresh.tools, ("computer.task",))
        self.assertEqual(computer_chat_budget_seconds(settings, "再点等号"), 660.0)

    async def test_phone_followup_starts_the_desktop_loop(self) -> None:
        settings = _settings(self.root, always_direct=True)
        save_computer_session(
            settings,
            thread_id="11111111-1111-4111-8111-111111111111",
            task_id="ctsk_old",
            goal="打开计算器",
            status="done",
        )
        port, loop = await self._dispatch("再点等号", always_direct=True)
        self.assertGreaterEqual(loop.await_count, 1)
        reply = "\n".join(port.replies)
        self.assertIn("probe", reply)

    async def test_blocked_keyword_does_not_start_loop(self) -> None:
        port, loop = await self._dispatch(_BLOCKED, always_direct=True)
        self.assertEqual(loop.await_count, 0)
        reply = "\n".join(port.replies)
        self.assertIn("受限关键词", reply)
        self.assertNotIn("确认执行", reply)

    async def test_human_takeover_stops_single_action_without_a_running_task(self) -> None:
        from conveyor.desktop.desktop_computer_requests import get_active_task, list_recent_computer_tasks
        from conveyor.desktop.human_takeover import HumanTakeoverStore
        from handlers.tools.computer_tools import exec_computer_action

        settings = replace(
            _settings(self.root, always_direct=True),
            conveyor_computer_backend="fake",
        )
        HumanTakeoverStore(settings).start(reason="operator_requested", ttl_seconds=300)
        text = await exec_computer_action(settings, '{"action":"click","x":1,"y":2}')
        self.assertIn("人工接管", text)
        self.assertIn("控制桌面", text)
        self.assertNotIn("KeyError", text)
        self.assertIsNone(get_active_task(settings))
        tasks = list_recent_computer_tasks(settings, limit=5)
        self.assertTrue(tasks)
        self.assertTrue(all(task.get("status") != "running" for task in tasks))

    async def test_failed_step_is_not_reported_done(self) -> None:
        from conveyor.desktop.desktop_computer_requests import list_recent_computer_tasks
        from handlers.tools.computer_tools import exec_computer_action

        class FailedBackend:
            async def execute_step(self, settings, task_id, step_id, action):
                return {"result_ok": False, "error": "target_app_not_found"}

        settings = replace(
            _settings(self.root, always_direct=True),
            conveyor_computer_backend="fake",
        )
        with patch(
            "conveyor.desktop.desktop_computer_loop.build_backend",
            return_value=FailedBackend(),
        ):
            text = await exec_computer_action(settings, '{"action":"click","x":10,"y":20}')
        self.assertNotIn("动作已执行", text)
        self.assertIn("失败", text)
        self.assertIn("target_app_not_found", text)
        tasks = list_recent_computer_tasks(settings, limit=5)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "error")
        self.assertNotEqual(tasks[0]["status"], "done")
        trajectory = tasks[0].get("trajectory") or []
        self.assertTrue(trajectory)
        self.assertFalse(trajectory[-1].get("result_ok"))
        self.assertEqual(trajectory[-1].get("error"), "target_app_not_found")
