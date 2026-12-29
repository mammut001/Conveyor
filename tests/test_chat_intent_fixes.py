"""Phone decider notices, and a claimed action when goal create hits a locked database."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from conveyor.agents import chat_intents
from conveyor.agents import supervisor_goals as goals_mod
from conveyor.agents import supervisor_service as svc
from handlers import chat_intents_phone
from tests.test_chat_intents import _start_available_executor_patches
from tests.test_chat_intents_phone import FakePort, _msg
from tests.test_supervisor_api import _make_settings

_AMBIGUOUS = "帮我看下这个项目"
_NOTICE = "理解指令暂时用不了（密钥被拒绝），这次按普通聊天回答。可以到 设置 › 理解指令 看看。"
_ANSWER = "这是普通回答。"
_BUSY_OUTCOME = "没有完成：数据库正忙"
_BUSY_FOLLOW_UP = "刚才数据库正忙，这一步可能没有完成。请到「项目」页看一下；如果没有，再跟我说一次就行。"


def _rejected_decider_patches():
    health = {
        "provider": "gemini",
        "consecutive_failures": 3,
        "last_error_kind": "auth",
        "last_error_at": "2026-11-17T00:00:00Z",
        "last_ok_at": None,
        "last_error_message": "密钥被拒绝了（谷歌说绑定的账号已删除或停用）",
        "unhealthy": True,
    }
    return (
        patch.object(chat_intents.intent_decider, "is_configured", return_value=True),
        patch.object(chat_intents.intent_decider, "decide_intent", return_value=None),
        patch.object(chat_intents.intent_decider, "get_decider_health", return_value=health),
    )


class _NoticeFailsPort(FakePort):
    """Record every reply; sending the decider notice raises."""

    def __init__(self) -> None:
        super().__init__()
        self.attempts: list[str] = []

    async def reply(self, msg, text: str) -> str:
        self.attempts.append(text)
        if "理解指令" in (text or ""):
            raise RuntimeError("notice send failed")
        return await super().reply(msg, text)


class PhoneDeciderNoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-intent-fixes-")
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root / "env")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_rejected_key_sends_the_notice_on_telegram_and_feishu(self) -> None:
        feishu_settings = replace(
            _make_settings(self.root / "feishu-env"),
            lark_allowed_open_id="ou_owner",
        )
        cases = (
            ("telegram", self.settings, _msg("telegram", "c1", _AMBIGUOUS, operator_id="1")),
            ("feishu", feishu_settings, _msg("feishu", "fc1", _AMBIGUOUS, operator_id="ou_owner")),
        )
        for channel, settings, msg in cases:
            with self.subTest(channel=channel):
                port = FakePort()
                configured, decide, health = _rejected_decider_patches()
                with configured, decide, health:
                    handled = await chat_intents_phone.maybe_handle(msg, port, settings, msg.text)
                self.assertFalse(handled)
                self.assertEqual(port.replies, [_NOTICE])

                # Already recorded: the next ambiguous message in six hours stays quiet.
                again = FakePort()
                configured, decide, health = _rejected_decider_patches()
                with configured, decide, health:
                    handled_again = await chat_intents_phone.maybe_handle(
                        msg, again, settings, msg.text,
                    )
                self.assertFalse(handled_again)
                self.assertEqual(again.replies, [])

    async def test_failed_notice_send_does_not_stop_the_answer(self) -> None:
        msg = _msg("telegram", "c1", _AMBIGUOUS, operator_id="1")
        port = _NoticeFailsPort()
        configured, decide, health = _rejected_decider_patches()
        with configured, decide, health:
            with self.assertLogs(chat_intents_phone.logger, level="ERROR") as logs:
                handled = await chat_intents_phone.maybe_handle(msg, port, self.settings, msg.text)
        # Falls through so the caller can still send the normal chat answer.
        self.assertFalse(handled)
        await port.reply(msg, _ANSWER)
        self.assertEqual(port.attempts[0], _NOTICE)
        self.assertEqual(port.replies, [_ANSWER])
        self.assertTrue(any("notice send failed" in line for line in logs.output))

        # A turn that is handled still sends its answer after the notice send fails.
        answered = _NoticeFailsPort()
        answer = "已经记下了。"

        async def turn(settings, session_id, raw, model=None):
            return True, answer, None, _NOTICE

        with patch.object(chat_intents, "resolve_intent_turn", turn):
            with self.assertLogs(chat_intents_phone.logger, level="ERROR") as logs:
                handled_answer = await chat_intents_phone.maybe_handle(
                    msg, answered, self.settings, msg.text,
                )
        self.assertTrue(handled_answer)
        self.assertEqual(answered.attempts, [_NOTICE, answer])
        self.assertEqual(answered.replies, [answer])
        self.assertTrue(any("notice send failed" in line for line in logs.output))

    async def test_notice_is_replied_before_the_answer(self) -> None:
        msg = _msg("telegram", "c1", _AMBIGUOUS, operator_id="1")
        port = FakePort()
        answer = "已经记下了。"

        async def turn(settings, session_id, raw, model=None):
            return True, answer, None, _NOTICE

        with patch.object(chat_intents, "resolve_intent_turn", turn):
            handled = await chat_intents_phone.maybe_handle(msg, port, self.settings, msg.text)
        self.assertTrue(handled)
        self.assertEqual(port.replies, [_NOTICE, answer])


class LockedDatabaseActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-intent-locked-")
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root / "env")
        _start_available_executor_patches(self)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_goal_create_locked_returns_busy_message_and_keeps_the_card_used(self) -> None:
        created = svc.create_managed_project(self.settings, name="todo-app")
        repo_id = created["repository"]["id"]
        card = chat_intents.create_action_card(
            self.settings,
            session_id="web:web-console:locked",
            title="确认开始持续改进",
            text="准备开始。",
            buttons=[
                {
                    "label": "开始",
                    "action": "confirm_start_timed_goal",
                    "style": "primary",
                    "client_payload": {},
                    "server_payload": {
                        "repo_id": repo_id,
                        "duration_minutes": 60,
                        "goal_text": "把首页做好",
                    },
                }
            ],
        )
        action_id = card["buttons"][0]["id"]
        with patch.object(
            goals_mod,
            "create_goal",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            with self.assertLogs(chat_intents.logger, level="ERROR") as logs:
                status, res = chat_intents.execute_action(None, self.settings, action_id)

        self.assertEqual(status, 200)
        self.assertEqual(res["outcome"], _BUSY_OUTCOME)
        follow = res["follow_up_message"]
        self.assertEqual(follow["text"], _BUSY_FOLLOW_UP)
        self.assertNotIn("action_card", follow)
        self.assertNotIn("client_action", res)
        self.assertTrue(res["card"]["used"])
        self.assertEqual(res["card"]["outcome"], _BUSY_OUTCOME)
        self.assertEqual(goals_mod.list_goals(self.settings), [])
        self.assertTrue(any("database is locked" in line for line in logs.output))

        replay_status, replay_body = chat_intents.execute_action(None, self.settings, action_id)
        self.assertEqual(replay_status, 409)
        self.assertEqual(replay_body["error_code"], "action_already_used")


if __name__ == "__main__":
    unittest.main()
