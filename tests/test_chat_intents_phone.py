"""Owner-only phone chat intents: dispatch routing, Telegram action callbacks
(execute-once / replay / wrong-user-or-chat), navigation-only fallback, and the
Feishu numbered-choice flow. Hermetic — fake ports, disposable SQLite/git, no
network, no real executors.
"""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from channel.types import InboundMessage
from conveyor.agents import chat_intents
from conveyor.agents import supervisor_service as svc
from conveyor.agents import supervisor_goals as goals_mod
from conveyor.core.transcript_store import get_transcript_store, session_identity
from handlers import chat_intents_phone
from handlers.dispatch import dispatch
from handlers.session import build_context_prompt, get_recent_turns
from tests.test_chat_intents import _start_available_executor_patches
from tests.test_supervisor_api import _make_settings


@dataclass
class FakePort:
    replies: list[str] = field(default_factory=list)
    # (text, rows) for every reply_with_buttons call; rows keep callback_data.
    button_msgs: list[tuple[str, list[list[dict]]]] = field(default_factory=list)
    supports_inline_buttons: bool = False
    supports_attachments: bool = False
    handles_transcript_directly: bool = False

    async def reply(self, msg: InboundMessage, text: str) -> str:
        self.replies.append(text)
        return "r"

    async def send_new(self, msg: InboundMessage, text: str) -> str:
        self.replies.append(text)
        return "n"

    async def edit_progress(self, msg: InboundMessage, placeholder_id: Any, text: str) -> bool:
        return True

    async def reply_with_buttons(self, msg: InboundMessage, text: str, buttons) -> str:
        self.replies.append(text)
        self.button_msgs.append((text, [list(row) for row in buttons]))
        return "b"


def _msg(channel: str, chat_id: str, text: str, *, operator_id: str, chat_type: str = "p2p") -> InboundMessage:
    return InboundMessage(
        channel=channel,
        operator_id=operator_id,
        chat_id=chat_id,
        message_id="m1",
        text=text,
        chat_type=chat_type,
    )


def _cancel_card(settings: Any, session_id: str) -> dict[str, Any]:
    return chat_intents.create_action_card(
        settings, session_id=session_id, title="t", text="选一个",
        buttons=[{"label": "取消", "action": "cancel_action",
                  "server_payload": {"outcome": "已取消测试"}}],
    )


class PhoneChatIntentsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-phone-intents-")
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root / "env")
        self.runner = AsyncMock()
        _start_available_executor_patches(self)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def _tg(self, text: str, *, chat_id: str = "c1", operator_id: str = "1") -> InboundMessage:
        return _msg("telegram", chat_id, text, operator_id=operator_id)

    def _fs(self, text: str, *, chat_id: str = "fc1", operator_id: str = "ou_owner") -> InboundMessage:
        return _msg("feishu", chat_id, text, operator_id=operator_id)

    def _callback_ids(self, port: FakePort) -> list[str]:
        ids: list[str] = []
        for _text, rows in port.button_msgs:
            for row in rows:
                for button in row:
                    cb = str(button.get("callback_data") or "")
                    if cb.startswith("ci:"):
                        ids.append(cb[3:])
        return ids

    def _button_labels(self, port: FakePort) -> list[str]:
        return [b["text"] for _t, rows in port.button_msgs for row in rows for b in row]

    def _transcript_rows(self, settings: Any, msg: InboundMessage) -> list[dict[str, Any]]:
        sid = session_identity(msg.channel, msg.chat_id, msg.operator_id)
        return get_transcript_store(settings).messages(sid)

    # -- routing gate --------------------------------------------------------

    async def test_dispatch_routes_owner_private_intent(self) -> None:
        port = FakePort(supports_inline_buttons=True)
        await dispatch(self._tg("帮我创建一个 repo 叫 todo-app"), port, self.settings, self.runner)
        # A card was rendered with a single-use inline button, and the repo exists.
        self.assertTrue(port.button_msgs)
        ids = self._callback_ids(port)
        self.assertEqual(len(ids), 1)
        self.assertTrue(ids[0].startswith("act_"))
        self.assertEqual([r["name"] for r in svc.list_repositories(self.settings)], ["todo-app"])

    async def test_maybe_handle_leaves_groups_and_non_owners_alone(self) -> None:
        port = FakePort(supports_inline_buttons=True)
        intent = "帮我创建一个 repo 叫 todo-app"

        group = _msg("telegram", "g1", intent, operator_id="1", chat_type="group")
        self.assertFalse(await chat_intents_phone.maybe_handle(group, port, self.settings, intent))
        self.assertEqual(port.button_msgs, [])
        self.assertEqual(svc.list_repositories(self.settings), [])

        non_owner = self._tg(intent, operator_id="999")
        self.assertFalse(await chat_intents_phone.maybe_handle(non_owner, port, self.settings, intent))
        self.assertEqual(port.button_msgs, [])
        self.assertEqual(svc.list_repositories(self.settings), [])

    async def test_dispatch_refuses_non_owner_before_intents(self) -> None:
        port = FakePort(supports_inline_buttons=True)
        await dispatch(self._tg("帮我创建一个 repo 叫 todo-app", operator_id="999"),
                       port, self.settings, self.runner)
        self.assertEqual(svc.list_repositories(self.settings), [])
        self.assertIn("Unauthorized", "\n".join(port.replies))

    # -- navigation-only buttons become text ---------------------------------

    async def test_navigation_only_button_becomes_text_hint(self) -> None:
        card = chat_intents.create_action_card(
            self.settings, session_id="telegram:c1", title="目标进度",
            text="已经开始了。",
            buttons=[{"label": "查看进度", "action": "open_goal_progress", "client_payload": {}}],
        )
        port = FakePort(supports_inline_buttons=True)
        await chat_intents_phone._render_card(
            self._tg(""), port, self.settings, "telegram:c1", "已经开始了。", card,
        )
        # No pressable button; the web-only navigation becomes a plain hint.
        self.assertEqual(port.button_msgs, [])
        joined = "\n".join(port.replies)
        self.assertIn("网页", joined)
        self.assertNotIn("查看进度", joined)

    async def test_action_button_kept_while_navigation_becomes_hint(self) -> None:
        # The create-project card mixes a nav-only and an actionable button.
        port = FakePort(supports_inline_buttons=True)
        await chat_intents_phone.maybe_handle(
            self._tg("帮我创建一个 repo 叫 todo-app"), port, self.settings,
            "帮我创建一个 repo 叫 todo-app",
        )
        self.assertEqual(self._button_labels(port), ["让它开始干活"])  # 打开项目 is navigation-only
        self.assertIn("网页", "\n".join(port.replies))

    # -- Telegram action callback -------------------------------------------

    async def test_action_runs_once_then_refuses_replay(self) -> None:
        action_id = _cancel_card(self.settings, "telegram:c1")["buttons"][0]["id"]

        port = FakePort()
        await chat_intents_phone.run_action(self.settings, self._tg(""), port, action_id)
        self.assertIn("已取消测试", "\n".join(port.replies))

        replay = FakePort()
        await chat_intents_phone.run_action(self.settings, self._tg(""), replay, action_id)
        self.assertIn("已经处理过", "\n".join(replay.replies))

    async def test_action_refuses_a_different_user_and_a_different_chat(self) -> None:
        # Different user (same chat): refused by the owner gate, action untouched.
        card_user = _cancel_card(self.settings, "telegram:c1")
        port_user = FakePort()
        await chat_intents_phone.run_action(
            self.settings, self._tg("", operator_id="999"), port_user, card_user["buttons"][0]["id"])
        self.assertIn("只有老板本人", "\n".join(port_user.replies))
        self.assertNotIn("已取消测试", "\n".join(port_user.replies))

        # Different chat (owner): refused by the per-chat binding, action untouched.
        card_chat = _cancel_card(self.settings, "telegram:c1")
        port_chat = FakePort()
        await chat_intents_phone.run_action(
            self.settings, self._tg("", chat_id="c2"), port_chat, card_chat["buttons"][0]["id"])
        self.assertIn("不是发给你的操作", "\n".join(port_chat.replies))
        self.assertNotIn("已取消测试", "\n".join(port_chat.replies))

    async def test_telegram_start_goal_button_then_nav_only_follow_up(self) -> None:
        svc.create_managed_project(self.settings, name="todo-app")
        port = FakePort(supports_inline_buttons=True)
        await chat_intents_phone.maybe_handle(
            self._tg("在 todo-app 上迭代 2 小时，把首页做好"), port, self.settings,
            "在 todo-app 上迭代 2 小时，把首页做好",
        )
        start_id = None
        for _text, rows in port.button_msgs:
            for row in rows:
                for button in row:
                    if button["text"] == "开始":
                        start_id = button["callback_data"][3:]
        self.assertIsNotNone(start_id)

        result = FakePort()
        await chat_intents_phone.run_action(self.settings, self._tg(""), result, start_id)
        self.assertTrue(goals_mod.list_goals(self.settings))
        # The "已开始持续改进" follow-up carries only a navigation-only button.
        self.assertEqual(result.button_msgs, [])
        self.assertIn("已经开始了", "\n".join(result.replies))
        self.assertIn("网页", "\n".join(result.replies))

    # -- Feishu numbered fallback -------------------------------------------

    async def test_feishu_numbered_options_resolve_choice_one(self) -> None:
        settings = replace(self.settings, lark_allowed_open_id="ou_owner")
        svc.create_managed_project(settings, name="todo-app")

        port = FakePort()
        await chat_intents_phone.maybe_handle(
            self._fs("在 todo-app 上迭代 2 小时，把首页做好"), port, settings,
            "在 todo-app 上迭代 2 小时，把首页做好",
        )
        # Feishu gets numbered text, not inline buttons.
        self.assertEqual(port.button_msgs, [])
        joined = "\n".join(port.replies)
        self.assertIn("1. 开始", joined)
        self.assertIn("回复数字选择", joined)

        # The owner's next message 「1」 runs the first stored action (开始).
        reply = FakePort()
        await chat_intents_phone.maybe_handle(self._fs("1"), reply, settings, "1")
        self.assertTrue(goals_mod.list_goals(settings))
        self.assertIn("已经开始了", "\n".join(reply.replies))

    async def test_prefill_reply_on_phone_omits_web_input_claim(self) -> None:
        feishu_settings = replace(self.settings, lark_allowed_open_id="ou_owner")
        cases = (
            ("telegram", self.settings, self._tg("帮我创建一个 repo 叫 tg-shop，持续改进 5 小时：做商城"), "tg-shop"),
            ("feishu", feishu_settings, self._fs("帮我创建一个 repo 叫 fs-shop，持续改进 5 小时：做商城"), "fs-shop"),
        )
        for channel, settings, msg, repo_name in cases:
            with self.subTest(channel=channel):
                port = FakePort(supports_inline_buttons=(channel == "telegram"))
                await chat_intents_phone.maybe_handle(msg, port, settings, msg.text)
                if channel == "telegram":
                    action_id = self._callback_ids(port)[0]
                else:
                    action_id = chat_intents.pop_pending_choice(settings, f"feishu:{msg.chat_id}")[0]
                turns_before = get_recent_turns(settings, msg)
                rows_before = self._transcript_rows(settings, msg)
                reply = FakePort()
                await chat_intents_phone.run_action(settings, msg, reply, action_id)
                expected = f"把这句话补全再发给我：在 {repo_name} 上持续改进 5 小时：做商城"
                self.assertEqual(reply.replies, [expected])
                self.assertNotIn("已填到输入框", "\n".join(reply.replies))
                # Phone prefill press is recorded once with the phone text, not the web outcome.
                turns_after = get_recent_turns(settings, msg)
                self.assertEqual(len(turns_after), len(turns_before) + 1)
                self.assertEqual(turns_after[-1]["user"], "点击「让它开始干活」")
                self.assertEqual(turns_after[-1]["assistant"], expected)
                self.assertEqual(turns_after[-1]["kind"], "action_card")
                rows_after = self._transcript_rows(settings, msg)
                self.assertEqual(len(rows_after), len(rows_before) + 2)
                self.assertEqual(rows_after[-2]["content"], "点击「让它开始干活」")
                self.assertEqual(rows_after[-1]["content"], expected)

    # -- session and transcript recording -----------------------------------

    async def test_telegram_card_and_context_and_start_press_recorded_once(self) -> None:
        svc.create_managed_project(self.settings, name="todo-app")
        req_text = "在 todo-app 上迭代 2 小时，把首页做好"
        msg = self._tg(req_text)
        port = FakePort(supports_inline_buttons=True)

        self.assertTrue(await chat_intents_phone.maybe_handle(msg, port, self.settings, req_text))

        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["kind"], "action_card")
        self.assertEqual(turns[0]["user"], req_text)
        self.assertTrue(turns[0]["assistant"].startswith("[已发按钮卡，还没点：开始"))
        self.assertIn("准备在 todo-app", turns[0]["assistant"])

        rows = self._transcript_rows(self.settings, msg)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[0]["content"], req_text)
        self.assertNotIn("已发按钮卡", rows[1]["content"])
        self.assertNotIn("还没点", rows[1]["content"])
        self.assertIn("准备在 todo-app", rows[1]["content"])
        self.assertEqual(rows[1]["kind"], "action_card")

        ctx = build_context_prompt(self.settings, msg)
        self.assertIn(req_text, ctx)
        self.assertIn("还没点", ctx)

        start_id = next(
            b["callback_data"][3:]
            for _text, rows_btn in port.button_msgs
            for row in rows_btn
            for b in row
            if b["text"] == "开始"
        )
        result = FakePort()
        await chat_intents_phone.run_action(self.settings, self._tg(""), result, start_id)

        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["user"], "点击「开始」")
        self.assertIn("已经开始了", turns[1]["assistant"])
        self.assertEqual(turns[1]["kind"], "action_card")

        rows = self._transcript_rows(self.settings, msg)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "user", "assistant"])
        self.assertEqual(rows[2]["content"], "点击「开始」")
        self.assertIn("已经开始了", rows[3]["content"])
        self.assertIsNone(get_transcript_store(self.settings).get_session("telegram:c1"))

    async def test_press_with_follow_up_card_annotates_record_only(self) -> None:
        svc.create_managed_project(self.settings, name="todo-app")
        svc.create_managed_project(self.settings, name="notes-app")
        msg = self._tg("迭代 2 小时，把首页做好")
        port = FakePort(supports_inline_buttons=True)

        self.assertTrue(await chat_intents_phone.maybe_handle(msg, port, self.settings, msg.text))
        pick_id = next(
            b["callback_data"][3:]
            for _text, rows_btn in port.button_msgs
            for row in rows_btn
            for b in row
            if b["text"] == "todo-app"
        )
        follow = FakePort(supports_inline_buttons=True)
        await chat_intents_phone.run_action(self.settings, self._tg(""), follow, pick_id)

        self.assertTrue(follow.button_msgs)
        sent_text = follow.button_msgs[0][0]
        self.assertNotIn("还没点", sent_text)

        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 2)
        self.assertIn("还没点", turns[1]["assistant"])
        rows = self._transcript_rows(self.settings, msg)
        self.assertNotIn("已发按钮卡", rows[3]["content"])
        self.assertNotIn("还没点", rows[3]["content"])
        self.assertEqual(rows[3]["content"], sent_text)

    async def test_refusals_and_failed_stop_record_nothing(self) -> None:
        msg = self._tg("")
        card = _cancel_card(self.settings, "telegram:c1")
        action_id = card["buttons"][0]["id"]

        await chat_intents_phone.run_action(self.settings, msg, FakePort(), action_id)
        self.assertEqual(len(get_recent_turns(self.settings, msg)), 1)
        self.assertEqual(get_recent_turns(self.settings, msg)[0]["user"], "点击「取消」")
        self.assertEqual(get_recent_turns(self.settings, msg)[0]["assistant"], "已取消测试")
        self.assertEqual(len(self._transcript_rows(self.settings, msg)), 2)

        # Replay, wrong chat, non-owner, and expired id add nothing.
        await chat_intents_phone.run_action(self.settings, msg, FakePort(), action_id)
        other_chat = self._tg("", chat_id="c2")
        await chat_intents_phone.run_action(self.settings, other_chat, FakePort(), action_id)
        non_owner = self._tg("", operator_id="999")
        await chat_intents_phone.run_action(self.settings, non_owner, FakePort(), action_id)
        await chat_intents_phone.run_action(self.settings, msg, FakePort(), "act_expired_missing")

        self.assertEqual(len(get_recent_turns(self.settings, msg)), 1)
        self.assertEqual(len(self._transcript_rows(self.settings, msg)), 2)
        self.assertEqual(get_recent_turns(self.settings, other_chat), [])
        self.assertEqual(self._transcript_rows(self.settings, other_chat), [])
        self.assertEqual(get_recent_turns(self.settings, non_owner), [])
        self.assertEqual(self._transcript_rows(self.settings, non_owner), [])

        # Failed stop sends the error reply and records it once so the old card is closed.
        fail_card = chat_intents.create_action_card(
            self.settings,
            session_id="telegram:c1",
            title="t",
            text="停吗",
            buttons=[{"label": "停止", "action": "confirm_stop_goal", "server_payload": {"goal_id": "missing"}}],
        )
        fail_port = FakePort()
        await chat_intents_phone.run_action(self.settings, msg, fail_port, fail_card["buttons"][0]["id"])
        self.assertEqual(len(fail_port.replies), 1)
        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["user"], "点击「停止」")
        self.assertEqual(turns[1]["assistant"], fail_port.replies[0])
        self.assertEqual(turns[1]["kind"], "action_card")
        rows = self._transcript_rows(self.settings, msg)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2]["content"], "点击「停止」")
        self.assertEqual(rows[3]["content"], fail_port.replies[0])

        # Replay of the failed stop card stays unrecorded.
        await chat_intents_phone.run_action(self.settings, msg, FakePort(), fail_card["buttons"][0]["id"])
        self.assertEqual(len(get_recent_turns(self.settings, msg)), 2)
        self.assertEqual(len(self._transcript_rows(self.settings, msg)), 4)

        # Failed 开始 press records the failure text once (no dead 「还没点」 card left last).
        start_fail_card = chat_intents.create_action_card(
            self.settings,
            session_id="telegram:c1",
            title="t",
            text="开始吗",
            buttons=[{
                "label": "开始",
                "action": "confirm_start_timed_goal",
                "server_payload": {"repo_id": "missing", "duration_minutes": 60, "goal_text": "demo"},
            }],
        )
        start_fail_port = FakePort()
        await chat_intents_phone.run_action(self.settings, msg, start_fail_port, start_fail_card["buttons"][0]["id"])
        self.assertEqual(len(start_fail_port.replies), 1)
        self.assertIn("找不到对应的项目", start_fail_port.replies[0])
        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[2]["user"], "点击「开始」")
        self.assertIn("找不到对应的项目", turns[2]["assistant"])
        self.assertEqual(turns[2]["kind"], "action_card")
        rows = self._transcript_rows(self.settings, msg)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[4]["content"], "点击「开始」")
        self.assertIn("找不到对应的项目", rows[5]["content"])

        # Replay of the failed 开始 card stays unrecorded.
        await chat_intents_phone.run_action(self.settings, msg, FakePort(), start_fail_card["buttons"][0]["id"])
        self.assertEqual(len(get_recent_turns(self.settings, msg)), 3)
        self.assertEqual(len(self._transcript_rows(self.settings, msg)), 6)

    async def test_feishu_card_and_choice_record_with_feishu_note_and_click(self) -> None:
        settings = replace(self.settings, lark_allowed_open_id="ou_owner")
        svc.create_managed_project(settings, name="todo-app")
        msg = self._fs("在 todo-app 上迭代 2 小时，把首页做好")

        await chat_intents_phone.maybe_handle(msg, FakePort(), settings, msg.text)
        turns = get_recent_turns(settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertIn("1. 开始", turns[0]["assistant"])
        self.assertIn("失效", turns[0]["assistant"])
        rows = self._transcript_rows(settings, msg)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertNotIn("已发数字选项", rows[1]["content"])
        self.assertNotIn("还没选", rows[1]["content"])
        self.assertNotIn("失效", rows[1]["content"])
        self.assertIn("准备在 todo-app", rows[1]["content"])

        await chat_intents_phone.maybe_handle(self._fs("1"), FakePort(), settings, "1")
        turns = get_recent_turns(settings, msg)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["user"], "点击「开始」")
        self.assertFalse(any(t["user"] == "1" for t in turns))
        rows = self._transcript_rows(settings, msg)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "user", "assistant"])
        self.assertEqual(rows[2]["content"], "点击「开始」")

    async def test_text_only_reply_and_nav_only_card_have_no_note(self) -> None:
        msg = self._tg("现在有哪些定时任务和提醒？")
        port = FakePort(supports_inline_buttons=True)
        self.assertTrue(await chat_intents_phone.maybe_handle(msg, port, self.settings, msg.text))

        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["kind"], "chat")
        self.assertEqual(turns[0]["assistant"], port.replies[0])
        self.assertNotIn("还没点", turns[0]["assistant"])

        nav_card = chat_intents.create_action_card(
            self.settings,
            session_id="telegram:c1",
            title="项目已存在",
            text="已经有这个项目了。",
            buttons=[{"label": "打开项目", "action": "open_project", "client_payload": {}}],
        )
        self.assertEqual(
            chat_intents.card_context_text("已经有这个项目了。", nav_card, "telegram"),
            "已经有这个项目了。",
        )

    async def test_unhandled_with_notice_and_groups_record_nothing(self) -> None:
        group = _msg("telegram", "g1", "帮我创建一个 repo 叫 todo-app", operator_id="1", chat_type="group")
        non_owner = self._tg("帮我创建一个 repo 叫 todo-app", operator_id="999")
        self.assertFalse(await chat_intents_phone.maybe_handle(group, FakePort(), self.settings, group.text))
        self.assertFalse(await chat_intents_phone.maybe_handle(non_owner, FakePort(), self.settings, non_owner.text))
        self.assertEqual(get_recent_turns(self.settings, group), [])
        self.assertEqual(self._transcript_rows(self.settings, group), [])
        self.assertEqual(get_recent_turns(self.settings, non_owner), [])
        self.assertEqual(self._transcript_rows(self.settings, non_owner), [])

        msg = self._tg("今天天气怎么样")
        port = FakePort()
        with patch.object(
            chat_intents,
            "resolve_intent_turn",
            AsyncMock(return_value=(False, "", None, "理解指令暂时用不了")),
        ):
            handled = await chat_intents_phone.maybe_handle(msg, port, self.settings, msg.text)
        self.assertFalse(handled)
        self.assertEqual(port.replies, ["理解指令暂时用不了"])
        self.assertEqual(get_recent_turns(self.settings, msg), [])
        self.assertEqual(self._transcript_rows(self.settings, msg), [])

    async def test_direct_transcript_port_skips_mirror(self) -> None:
        svc.create_managed_project(self.settings, name="todo-app")
        msg = self._tg("在 todo-app 上迭代 2 小时，把首页做好")
        port = FakePort(supports_inline_buttons=True, handles_transcript_directly=True)
        self.assertTrue(await chat_intents_phone.maybe_handle(msg, port, self.settings, msg.text))
        self.assertEqual(len(get_recent_turns(self.settings, msg)), 1)
        self.assertEqual(self._transcript_rows(self.settings, msg), [])

    async def test_redaction_and_append_turn_failure(self) -> None:
        fake_key = "sk-fake0123456789abcdef0123456789"
        msg = self._tg(f"帮我创建一个 repo 叫 red-app，描述是 {fake_key}")
        port = FakePort(supports_inline_buttons=True)
        self.assertTrue(await chat_intents_phone.maybe_handle(msg, port, self.settings, msg.text))

        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertNotIn(fake_key, turns[0]["user"])
        self.assertIn("[REDACTED]", turns[0]["user"])
        rows = self._transcript_rows(self.settings, msg)
        self.assertNotIn(fake_key, rows[0]["content"])
        self.assertIn("[REDACTED]", rows[0]["content"])

        fail_msg = self._tg("现在有哪些定时任务和提醒？")
        fail_port = FakePort()
        cancel_id = _cancel_card(self.settings, "telegram:c1")["buttons"][0]["id"]
        action_port = FakePort()
        with patch("handlers.session.append_turn", side_effect=RuntimeError("disk full")):
            handled = await chat_intents_phone.maybe_handle(fail_msg, fail_port, self.settings, fail_msg.text)
            await chat_intents_phone.run_action(self.settings, self._tg(""), action_port, cancel_id)
        self.assertTrue(handled)
        self.assertTrue(fail_port.replies)
        self.assertIn("已取消测试", "\n".join(action_port.replies))

    def test_card_context_text_caps_long_labels(self) -> None:
        card = {
            "buttons": [
                {"label": "甲" * 50, "action": "cancel_action"},
                {"label": "乙" * 50, "action": "confirm_start_timed_goal"},
            ],
        }
        note = chat_intents.card_context_text("正文", card, "telegram")
        header, body = note.split("\n", 1)
        self.assertEqual(body, "正文")
        inner = header.removeprefix("[已发按钮卡，还没点：").removesuffix("]")
        self.assertEqual(len(inner), 80)
        self.assertTrue(inner.endswith("…"))


if __name__ == "__main__":
    unittest.main()
