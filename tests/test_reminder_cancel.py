"""「取消提醒 7」 and 「房租那个取消掉」 open the reminder cancel card, and only then cancel."""
from __future__ import annotations

import asyncio
import dataclasses
import importlib
import queue
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from channel.types import InboundMessage
from conveyor.core.transcript_store import get_transcript_store, session_identity
from conveyor.web.web_chat import WebChatPort, decide_tool_approval, run_web_chat
from handlers.reminder_cancel import AGENT_REPLY, GROUP_REPLY, NO_OWNER_REPLY, handle_chat, resolve
from handlers.session import append_turn, get_recent_turns
from handlers.tools.confirm import clear_all_pending, count_pending_for_context, get_pending_for_context
from personal_tools import cli
from personal_tools.reminders import cancel_summary
from personal_tools.store import PersonalToolsStore
from tests.test_computer_dispatch import FakePort, _msg, _settings

_dispatch_mod = importlib.import_module("handlers.dispatch")
FULLWIDTH = {ord(c): ord(c) + 0xFEE0 for c in "0123456789"}
OWNER = "12345"


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        clear_all_pending()
        self.addCleanup(clear_all_pending)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = _settings(Path(tmp.name), always_direct=False)

    def create(self, body: str) -> int:
        # The store, not cli.run: cli.run calls asyncio.run, which the async tests cannot nest.
        due = datetime.now(timezone.utc) + timedelta(days=1)
        return PersonalToolsStore(self.settings).create_reminder(OWNER, body, due).id

    def status(self, reminder_id: int) -> str:
        return PersonalToolsStore(self.settings).get_reminder(reminder_id).status

    def _web_msg(self, text: str) -> InboundMessage:
        return InboundMessage(channel="web", operator_id="web-console", chat_id="c1", message_id="m1", text=text)

    async def _web(self, text: str):
        q: queue.Queue = queue.Queue()
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="c1", message_id="m1", text=text)
        port = WebChatPort(q, self.settings, "web:web-console:c1", prompt=text)
        job, decider = AsyncMock(), Mock()
        with patch("handlers.jobs.handle_codex_job", job), \
                patch("conveyor.agents.intent_decider.decide_intent", decider):
            await run_web_chat(msg, port, self.settings, SimpleNamespace(name="pi"), text)
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        return events, job, decider

    async def _tg(self, text: str, *, buttons: bool = False):
        port = FakePort(supports_inline_buttons=buttons)
        job = AsyncMock()
        with patch.object(_dispatch_mod, "handle_codex_job", job), \
                patch("conveyor.agents.agent_lanes.runner_for_chat", lambda r, *a, **k: r):
            await _dispatch_mod.dispatch(_msg(text), port, self.settings, SimpleNamespace(name="pi"))
        return port, job


class ParserTest(_Base):
    def test_numbered_forms_open_the_card_for_that_reminder(self) -> None:
        rid = self.create("明天早上8点 交房租")
        fullwidth = str(rid).translate(FULLWIDTH)
        for text in (
            f"取消提醒 {rid}", f"取消提醒{rid}。", f"取消提醒 #{rid}", f"取消提醒 ＃{fullwidth}",
            f"取消提醒 {fullwidth}", f"取消 {rid} 号提醒", f"帮我把提醒 {rid} 取消", f"把提醒 {rid} 删掉",
            f"删除提醒 {rid}", f"删掉提醒 {rid}", f"把提醒 {rid} 去掉", f"撤销提醒 {rid}",
            f"提醒 {rid} 取消", f"cancel reminder {rid}",
        ):
            with self.subTest(text=text):
                self.assertEqual(resolve(self.settings, "web-console", text), (rid, None))

    def test_numbered_forms_for_a_missing_reminder_reply_without_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        self.assertEqual(resolve(self.settings, "web-console", "取消提醒 999"), (None, "提醒 #999 不存在或已取消。"))
        PersonalToolsStore(self.settings).cancel_reminder(OWNER, rid)
        self.assertEqual(resolve(self.settings, "web-console", f"取消提醒 {rid}"),
                         (None, f"提醒 #{rid} 不存在或已取消。"))

    def test_other_operator_cannot_reach_the_owner_reminder(self) -> None:
        rid = self.create("明天早上8点 交房租")
        self.assertEqual(resolve(self.settings, "99999", f"取消提醒 {rid}"),
                         (None, f"提醒 #{rid} 不存在或已取消。"))
        self.assertEqual(resolve(self.settings, OWNER, f"取消提醒 {rid}"), (rid, None))

    def test_unset_owner_is_a_clean_failure(self) -> None:
        rid = self.create("明天早上8点 交房租")
        no_owner = dataclasses.replace(self.settings, telegram_allowed_user_id=0)
        self.assertEqual(resolve(no_owner, "web-console", f"取消提醒 {rid}"), (None, NO_OWNER_REPLY))

    def test_sentences_that_are_not_a_cancel_request_pass_through(self) -> None:
        rid = self.create("明天早上8点 交房租")
        self.create("明天晚上8点 买菜")
        for template in (
            "取消", "取消提醒", "取消所有提醒", "不要取消提醒 {id}", "怎么取消提醒 {id}",
            "取消提醒 {id} 吗？", "取消提醒 {id} 和 8", "取消提醒 {id} 点那个",
            "取消提醒 {id}，然后提醒我交电费", "提醒我取消提醒 {id}", "房租那个取消掉了吗",
            "刚才那个取消掉", "取消提醒功能", "把取消提醒的按钮删掉", "写个函数取消提醒 {id}",
            "取消任务 {id}", "把 PR {id} 取消掉", "取消提醒 {id}\n好的", "取消提醒 {id} " + "很" * 40,
        ):
            text = template.format(id=rid)
            with self.subTest(text=text):
                self.assertEqual(resolve(self.settings, "web-console", text), (None, None))

    def test_everyday_wordings_open_the_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        for text in (
            f"「取消提醒 {rid}」", f"『取消提醒 {rid}』", f"“取消提醒 {rid}”", f"`取消提醒 {rid}`",
            f"帮我取消提醒 {rid}", f"请取消提醒 {rid}", f"麻烦帮我取消提醒 {rid}", f"请帮我取消提醒 {rid}",
            f"取消提醒 {rid} 号", f"把 {rid} 号提醒取消掉", f"{rid}号提醒取消", f"取消第 {rid} 条提醒",
            f"取消提醒：{rid}", f"取消提醒 {rid} 吧", f"取消掉提醒 {rid}", f"把提醒 {rid} 取消了",
            f"删除 {rid} 号提醒吧",
        ):
            with self.subTest(text=text):
                self.assertEqual(resolve(self.settings, "web-console", text), (rid, None))

    def test_text_forms_with_one_pending_match_open_the_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        self.create("明天晚上8点 买菜")
        for text in ("把房租的提醒取消掉", "房租那个提醒取消掉", "取消房租提醒", "取消房租那个提醒",
                     "帮我把房租的提醒取消", "删除房租的提醒", "删掉房租那个提醒", "把房租那个提醒删掉",
                     "取消交房租的提醒", "帮我取消房租的提醒", "请删除房租那个提醒"):
            with self.subTest(text=text):
                self.assertEqual(resolve(self.settings, "web-console", text), (rid, None))

    def test_text_form_without_reminder_word_needs_a_reminder_turn(self) -> None:
        rid = self.create("明天早上8点 交房租")
        self.create("明天晚上8点 买菜")
        msg = self._web_msg("房租那个取消掉")
        for text in ("房租那个取消掉", "取消房租那个"):
            with self.subTest(text=text):
                self.assertEqual(resolve(self.settings, "web-console", text, msg=msg), (None, None))
        append_turn(self.settings, msg, "提醒我交房租", "好的", mirror_transcript=False)
        for text in ("房租那个取消掉", "取消房租那个"):
            with self.subTest(text=text):
                self.assertEqual(resolve(self.settings, "web-console", text, msg=msg), (rid, None))
        append_turn(self.settings, msg, "今天天气怎么样", "晴", mirror_transcript=False)
        self.assertEqual(resolve(self.settings, "web-console", "房租那个取消掉", msg=msg), (None, None))

    def test_text_form_without_reminder_word_lists_several_matches_after_a_reminder_turn(self) -> None:
        first = self.create("明天早上8点 交电费")
        second = self.create("明天晚上8点 交电费")
        msg = self._web_msg("电费那个取消掉")
        append_turn(self.settings, msg, "提醒我交电费", "好的", mirror_transcript=False)
        target, reply = resolve(self.settings, "web-console", "电费那个取消掉", msg=msg)
        self.assertIsNone(target)
        self.assertIn(f"「取消提醒 {first}」", reply)
        self.assertIn(f"「取消提醒 {second}」", reply)

    def test_named_agent_that_cannot_cancel_gets_a_reply_and_no_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        with patch("conveyor.agents.named_agents.tool_allowed", return_value=False):
            self.assertEqual(resolve(self.settings, "web-console", f"取消提醒 {rid}", msg=self._web_msg("")),
                             (None, AGENT_REPLY))

    async def test_feishu_numbered_form_from_owner_gets_a_reply_and_no_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        settings = dataclasses.replace(self.settings, lark_allowed_open_id="ou_owner")
        port = FakePort()
        owner = InboundMessage(channel="feishu", operator_id="ou_owner", chat_id="oc_1", message_id="m1",
                               text=f"取消提醒 {rid}", chat_type="p2p")
        self.assertTrue(await handle_chat(owner, port, settings, None, owner.text))
        self.assertEqual(port.replies, [GROUP_REPLY])
        self.assertIsNone(get_pending_for_context("ou_owner", "oc_1", "feishu"))
        self.assertEqual(self.status(rid), "pending")

    async def test_feishu_reply_is_mirrored_to_the_transcript_store_once(self) -> None:
        rid = self.create("明天早上8点 交房租")
        settings = dataclasses.replace(self.settings, lark_allowed_open_id="ou_owner")
        owner = InboundMessage(channel="feishu", operator_id="ou_owner", chat_id="oc_1", message_id="m1",
                               text=f"取消提醒 {rid}", chat_type="p2p")
        await handle_chat(owner, FakePort(), settings, None, owner.text)
        rows = get_transcript_store(settings).messages(session_identity("feishu", "oc_1", "ou_owner"))
        self.assertEqual([(r["role"], r["content"]) for r in rows],
                         [("user", f"取消提醒 {rid}"), ("assistant", GROUP_REPLY)])

    async def test_feishu_numbered_form_from_someone_else_passes_through(self) -> None:
        rid = self.create("明天早上8点 交房租")
        settings = dataclasses.replace(self.settings, lark_allowed_open_id="ou_owner")
        port = FakePort()
        other = InboundMessage(channel="feishu", operator_id="ou_other", chat_id="oc_1", message_id="m1",
                               text=f"取消提醒 {rid}", chat_type="group")
        self.assertFalse(await handle_chat(other, port, settings, None, other.text))
        self.assertEqual(port.replies, [])

    def test_text_form_with_several_matches_and_no_reminder_word_passes_through(self) -> None:
        self.create("明天早上8点 交电费")
        self.create("明天晚上8点 交电费")
        for text in ("电费那个取消掉", "取消电费那个"):
            with self.subTest(text=text):
                self.assertEqual(resolve(self.settings, "web-console", text), (None, None))

    def test_text_form_with_several_matches_and_reminder_word_lists_numbers(self) -> None:
        first = self.create("明天早上8点 交电费")
        second = self.create("明天晚上8点 交电费")
        for text in ("把电费的提醒取消掉", "取消电费的提醒"):
            with self.subTest(text=text):
                target, reply = resolve(self.settings, "web-console", text)
                self.assertIsNone(target)
                self.assertIn(f"「取消提醒 {first}」", reply)
                self.assertIn(f"「取消提醒 {second}」", reply)

    def test_text_form_with_no_pending_match_passes_through(self) -> None:
        rid = self.create("明天早上8点 交房租")
        self.assertEqual(resolve(self.settings, "web-console", "水费那个取消掉"), (None, None))
        PersonalToolsStore(self.settings).cancel_reminder(OWNER, rid)
        self.assertEqual(resolve(self.settings, "web-console", "房租那个取消掉"), (None, None))

    def test_card_summary_has_number_time_and_content(self) -> None:
        rid = self.create("交房租")
        summary = cancel_summary(self.settings, "web-console", str(rid))
        self.assertRegex(summary, rf"^取消提醒 #{rid} · \d+月\d+日 周. \d\d:\d\d · 交房租$")
        self.assertIsNone(cancel_summary(self.settings, "web-console", "999"))

    def test_card_summary_truncates_long_text(self) -> None:
        rid = self.create("很" * 60)
        summary = cancel_summary(self.settings, "web-console", str(rid))
        self.assertIn("…", summary)
        self.assertLess(len(summary), 80)


class WebFlowTest(_Base):
    async def test_reminder_made_by_the_cli_is_cancelled_from_web(self) -> None:
        code, out = await asyncio.to_thread(cli.run, "reminders.create", "明天早上8点 交房租", settings=self.settings)
        self.assertEqual(code, 0, out)
        rid = int(out.split("#", 1)[1].split(" ", 1)[0])
        await self._web(f"取消提醒 {rid}")
        pending = get_pending_for_context("web-console", "c1", "web")
        outcome = await decide_tool_approval(pending, True, self.settings)
        self.assertTrue(outcome["executed"])
        self.assertEqual(self.status(rid), "cancelled")

    async def test_cancel_request_raises_one_card_and_runs_no_job(self) -> None:
        rid = self.create("明天早上8点 交房租")
        events, job, decider = await self._web(f"取消提醒 {rid}")
        approvals = [d for e, d in events if e == "approval"]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["tool_name"], "reminders.cancel")
        self.assertEqual(approvals[0]["arg"], str(rid))
        expected = cancel_summary(self.settings, "web-console", str(rid))
        self.assertEqual(approvals[0]["summary"], expected)
        job.assert_not_awaited()
        decider.assert_not_called()
        self.assertEqual(self.status(rid), "pending")

    async def test_summary_is_carried_in_transcript_history_and_approval_inbox(self) -> None:
        from conveyor.channels import approval_inbox
        from conveyor.web.web_chat_history import build_history

        rid = self.create("交房租")
        expected = cancel_summary(self.settings, "web-console", str(rid))
        events, _, _ = await self._web(f"取消提醒 {rid}")
        token = next(d["id"] for e, d in events if e == "approval")

        # Persisted metadata carries the summary.
        store = get_transcript_store(self.settings)
        sid = session_identity("web", "c1", "web-console")
        prompt_row = next(r for r in store.messages(sid) if r["kind"] == "tool_approval")
        self.assertEqual(prompt_row["metadata"]["summary"], expected)

        # Pending history after reload carries the summary.
        hist_pending = build_history({"messages": store.messages(sid)})
        appr_pending = next(m["approval"] for m in hist_pending if m.get("approval"))
        self.assertEqual(appr_pending["status"], "pending")
        self.assertEqual(appr_pending["summary"], expected)

        # Approval inbox (待处理 page) carries the summary.
        inbox_items = approval_inbox.list_items(
            self.settings, SimpleNamespace(list_approvals=lambda: []),
        )
        inbox_row = next(it for it in inbox_items if it["id"] == token)
        self.assertEqual(inbox_row["summary"], expected)

        # Resolved history after 批准 carries the summary.
        pending = get_pending_for_context("web-console", "c1", "web")
        await decide_tool_approval(pending, True, self.settings)
        hist_done = build_history({"messages": store.messages(sid)})
        appr_done = next(m["approval"] for m in hist_done if m.get("approval"))
        self.assertEqual(appr_done["status"], "approved")
        self.assertEqual(appr_done["summary"], expected)

    async def test_legacy_card_without_summary_and_other_tools_omit_summary(self) -> None:
        from conveyor.web.web_chat_history import build_history

        legacy = {
            "role": "assistant", "content": "⚠️ 危险操作需确认", "kind": "tool_approval", "created_at": "",
            "metadata": {"approval_id": "old-tok", "tool_name": "reminders.cancel", "arg": "8"},
        }
        other = {
            "role": "assistant", "content": "⚠️ 危险操作需确认", "kind": "tool_approval", "created_at": "",
            "metadata": {
                "approval_id": "oth-tok", "tool_name": "pi.destructive_task",
                "arg": "/tmp/x", "summary": "should not leak",
            },
        }
        hist = build_history({"messages": [legacy, other]})
        self.assertNotIn("summary", hist[0]["approval"])
        self.assertNotIn("summary", hist[1]["approval"])

    async def test_non_reminder_tool_approval_metadata_omits_summary(self) -> None:
        q: queue.Queue = queue.Queue()
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="c2", message_id="m1", text="删除 /srv/a")
        port = WebChatPort(q, self.settings, "web:web-console:c2", prompt=msg.text)
        await run_web_chat(msg, port, self.settings, SimpleNamespace(name="pi"), msg.text)
        sid = session_identity("web", "c2", "web-console")
        prompt_row = next(r for r in get_transcript_store(self.settings).messages(sid) if r["kind"] == "tool_approval")
        self.assertEqual(prompt_row["metadata"]["tool_name"], "pi.destructive_task")
        self.assertNotIn("summary", prompt_row["metadata"])

    async def test_text_form_raises_card_for_the_single_match(self) -> None:
        rid = self.create("明天早上8点 交房租")
        append_turn(self.settings, self._web_msg(""), "提醒我交房租", "好的", mirror_transcript=False)
        events, job, _ = await self._web("房租那个取消掉")
        approvals = [d for e, d in events if e == "approval"]
        self.assertEqual([a["arg"] for a in approvals], [str(rid)])
        job.assert_not_awaited()

    async def test_delete_word_gets_the_cancel_card_not_pi_destructive(self) -> None:
        rid = self.create("明天早上8点 交房租")
        events, job, _ = await self._web(f"删除提醒 {rid}")
        approvals = [d for e, d in events if e == "approval"]
        self.assertEqual([a["tool_name"] for a in approvals], ["reminders.cancel"])
        job.assert_not_awaited()

    async def test_path_delete_still_raises_pi_destructive(self) -> None:
        events, _, _ = await self._web("删除 /srv/a")
        approvals = [d for e, d in events if e == "approval"]
        self.assertEqual([a["tool_name"] for a in approvals], ["pi.destructive_task"])

    async def test_approve_cancels_the_reminder(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._web(f"取消提醒 {rid}")
        pending = get_pending_for_context("web-console", "c1", "web")
        self.assertIsNotNone(pending)
        outcome = await decide_tool_approval(pending, True, self.settings)
        self.assertTrue(outcome["executed"])
        self.assertEqual(self.status(rid), "cancelled")

    async def test_reject_leaves_the_reminder_pending(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._web(f"取消提醒 {rid}")
        pending = get_pending_for_context("web-console", "c1", "web")
        outcome = await decide_tool_approval(pending, False, self.settings)
        self.assertEqual(outcome["status"], "rejected")
        self.assertEqual(self.status(rid), "pending")

    async def test_card_is_recorded_in_the_conversation(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._web(f"取消提醒 {rid}")
        last = get_recent_turns(self.settings, self._web_msg(""))[-1]
        self.assertEqual(last["user"], f"取消提醒 {rid}")
        self.assertRegex(last["assistant"], rf"^已弹出确认卡：取消提醒 #{rid} · .+ · .+（还没执行）$")

    async def test_repeated_command_leaves_one_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._web(f"取消提醒 {rid}")
        await self._web(f"取消提醒 {rid}")
        self.assertEqual(count_pending_for_context("web-console", "c1", "web"), 1)

    async def test_named_agent_that_cannot_cancel_gets_no_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        with patch("conveyor.agents.named_agents.tool_allowed", return_value=False):
            events, job, _ = await self._web(f"取消提醒 {rid}")
        self.assertEqual([d for e, d in events if e == "approval"], [])
        self.assertTrue(any(AGENT_REPLY in str(d) for e, d in events))
        self.assertIsNone(get_pending_for_context("web-console", "c1", "web"))
        job.assert_not_awaited()

    async def test_typed_cancel_while_card_is_open_rejects_the_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._web(f"取消提醒 {rid}")
        events, job, _ = await self._web("取消")
        self.assertEqual([d for e, d in events if e == "approval"], [])
        job.assert_not_awaited()
        self.assertIsNone(get_pending_for_context("web-console", "c1", "web"))
        self.assertEqual(self.status(rid), "pending")


class TelegramFlowTest(_Base):
    async def test_numbered_card_with_buttons_then_confirm_cancels(self) -> None:
        rid = self.create("明天早上8点 交房租")
        port, job = await self._tg(f"取消提醒 {rid}", buttons=True)
        job.assert_not_awaited()
        self.assertEqual(len(port.replies), 1)
        self.assertIn(f"取消提醒 #{rid}", port.replies[0])
        pending = get_pending_for_context(OWNER, "chat-1", "telegram")
        self.assertIsNotNone(pending)
        outcome = await decide_tool_approval(pending, True, self.settings)
        self.assertTrue(outcome["executed"])
        self.assertEqual(self.status(rid), "cancelled")

    async def test_typed_confirm_cancels(self) -> None:
        rid = self.create("明天早上8点 交房租")
        port, job = await self._tg(f"取消提醒 {rid}")
        job.assert_not_awaited()
        self.assertEqual(get_pending_for_context(OWNER, "chat-1", "telegram").tool_name, "reminders.cancel")
        await self._tg("确认")
        self.assertEqual(self.status(rid), "cancelled")

    async def test_typed_cancel_rejects_the_card_and_keeps_the_reminder(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._tg(f"取消提醒 {rid}")
        await self._tg("取消")
        self.assertIsNone(get_pending_for_context(OWNER, "chat-1", "telegram"))
        self.assertEqual(self.status(rid), "pending")

    async def test_delete_word_and_text_form_raise_the_cancel_card(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._tg(f"删除提醒 {rid}")
        self.assertEqual(get_pending_for_context(OWNER, "chat-1", "telegram").tool_name, "reminders.cancel")
        await self._tg("取消")
        await self._tg("房租那个取消掉")
        self.assertEqual(get_pending_for_context(OWNER, "chat-1", "telegram").arg, str(rid))

    async def test_card_is_mirrored_to_the_transcript_store_once(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._tg(f"取消提醒 {rid}")
        rows = get_transcript_store(self.settings).messages(session_identity("telegram", "chat-1", OWNER))
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
        self.assertEqual(rows[0]["content"], f"取消提醒 {rid}")
        self.assertEqual(rows[1]["kind"], "tool_result")
        self.assertIn(f"已弹出确认卡：取消提醒 #{rid}", rows[1]["content"])

    async def test_card_and_typed_confirm_are_recorded_once(self) -> None:
        rid = self.create("明天早上8点 交房租")
        await self._tg(f"取消提醒 {rid}")
        self.assertIn("已弹出确认卡：取消提醒 #", get_recent_turns(self.settings, _msg(""))[-1]["assistant"])
        await self._tg("确认")
        turns = get_recent_turns(self.settings, _msg(""))
        self.assertEqual(turns[-1]["user"], "确认")
        self.assertEqual(turns[-1]["kind"], "tool_result")
        self.assertEqual(self.status(rid), "cancelled")

    async def test_path_delete_still_raises_pi_destructive(self) -> None:
        await self._tg("删除 /srv/a")
        pending = get_pending_for_context(OWNER, "chat-1", "telegram")
        self.assertEqual(pending.tool_name, "pi.destructive_task")


if __name__ == "__main__":
    unittest.main()
