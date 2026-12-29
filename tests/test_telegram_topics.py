"""Unit tests for Telegram Forum Topics (`telegram_topics.py` & `channel/telegram.py`)."""
from __future__ import annotations

from dataclasses import replace
import asyncio
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from agent_coordination import agent_channel_routing as routing
from conveyor.agents import agent_context as ac
from conveyor.agents.agents import AgentStore
from channel.telegram import TelegramChatOutbound, inbound_from_update, split_chat_thread
from conveyor.core.config import Settings
from conveyor.core.config import load_operator_profile, load_settings
from personal_tools.long_term_memory import allowed_for
from telegram.error import BadRequest
from conveyor.channels import telegram_topics


def _settings(root: Path) -> Settings:
    return replace(
        Settings(
            telegram_bot_token="test",
            telegram_allowed_user_id=1001,
            codex_workspace_root=root / "workspace",
            codex_bin="codex",
            codex_task_root=root / "tasks",
            codex_model=None,
            codex_timeout_seconds=30,
            codex_retry_429_delays_seconds=(),
            telegram_progress_seconds=1,
            codex_memory_root=root,
            user_timezone="UTC",
            agents_enabled=True,
        ),
        chat_mode="auto",
        chat_api_key="test",
        chat_model="mock",
    )


class TelegramTopicsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = _settings(Path(tmp.name))
        flags = patch.dict(
            os.environ,
            {
                "CONVEYOR_NAMED_AGENTS": "1",
                "CONVEYOR_AGENT_CONTEXT": "1",
                "CONVEYOR_AGENT_MAILBOX": "1",
                "CONVEYOR_AGENT_DELEGATION": "1",
                "CONVEYOR_MAIN_ROUTER": "1",
                "CONVEYOR_AGENT_CHANNEL_ROUTING": "1",
            },
        )
        flags.start()
        self.addCleanup(flags.stop)
        self.store = AgentStore(self.settings)
        self.finance = self.store.create(
            {"name": "Finance", "persona": "整理每月账单与预算", "tools_allowlist": []}
        )
        self.coder = self.store.create(
            {"name": "Coder", "persona": "负责代码维护与测试", "tools_allowlist": []}
        )

    def _fake_update(
        self,
        text: str,
        *,
        user_id: int = 1001,
        chat_id: int = -100998877,
        chat_type: str = "supergroup",
        is_forum: bool = True,
        is_topic_message: bool = True,
        thread_id: int | None = 42,
    ):
        user = SimpleNamespace(id=user_id, full_name="Owner", username="owner")
        chat = SimpleNamespace(id=chat_id, type=chat_type, is_forum=is_forum)
        msg = SimpleNamespace(
            message_id=777,
            text=text,
            caption=None,
            from_user=user,
            chat=chat,
            is_topic_message=is_topic_message,
            message_thread_id=thread_id,
            reply_to_message=None,
            quote=None,
            external_reply=None,
            photo=None,
            document=None,
            entities=(),
            caption_entities=(),
        )
        bot = SimpleNamespace(username="ConveyorBot", id=999999)
        return SimpleNamespace(
            effective_user=user,
            effective_chat=chat,
            effective_message=msg,
            get_bot=lambda: bot,
        )

    async def test_confirm_button_in_bound_topic_uses_the_topic_session(self) -> None:
        """Pending actions in a bound topic live under <chat>:topic:<tid>; the
        confirm button must resolve to that same scope, not the bare chat."""
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test", "TELEGRAM_ALLOWED_USER_ID": "1001"}):
            from conveyor.entrypoints import bot
        telegram_topics.bind_topic(self.settings, chat_id=-100998877, thread_id=42,
                                   operator="1001", agent_id=self.finance["id"])
        update = self._fake_update("", thread_id=42)
        update.callback_query = SimpleNamespace(data="tool:confirm:tok123", answer=AsyncMock(),
                                                message=update.effective_message)
        seen = {}

        async def fake_execute(inbound, port, settings, token):
            seen["chat_id"], seen["token"] = inbound.chat_id, token

        with patch("conveyor.entrypoints.bot.settings", self.settings), patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                patch("conveyor.entrypoints.bot.execute_confirmed", fake_execute), patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
            await bot.tool_callback(update, SimpleNamespace())
        self.assertEqual(seen, {"chat_id": "-100998877:topic:42", "token": "tok123"})

    def _bot(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test", "TELEGRAM_ALLOWED_USER_ID": "1001"}):
            from conveyor.entrypoints import bot
        return bot

    async def test_deep_button_in_bound_topic_uses_the_topic_session(self) -> None:
        bot = self._bot()
        telegram_topics.bind_topic(self.settings, chat_id=-100998877, thread_id=42,
                                   operator="1001", agent_id=self.finance["id"])
        update = self._fake_update("", thread_id=42)
        update.callback_query = SimpleNamespace(data="deep", answer=AsyncMock(), message=update.effective_message)
        dispatch = AsyncMock()
        with patch("conveyor.entrypoints.bot.settings", self.settings), patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                patch("conveyor.entrypoints.bot.dispatch", dispatch), patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
            await bot.deep_callback(update, SimpleNamespace())
        inbound = dispatch.await_args.args[0]
        self.assertEqual((inbound.chat_id, inbound.text), ("-100998877:topic:42", "/deep"))

    async def test_fix_and_memo_keep_newlines_and_indentation(self) -> None:
        bot = self._bot()
        body = "change foo\n    indented:\n      x = 1"
        for handler, command, expected in (
            (bot.fix_cmd, "/fix@ConveyorBot", "/fix " + body),
            (bot.run_cmd, "/run", "/run " + body),
            (bot.memo_cmd, "/memo", "记 " + body),
        ):
            update = self._fake_update(f"{command} {body}", thread_id=None, is_topic_message=False)
            dispatch = AsyncMock()
            with self.subTest(command=command), patch("conveyor.entrypoints.bot.settings", self.settings), \
                    patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                    patch("conveyor.entrypoints.bot.dispatch", dispatch), patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
                # context.args is what the old code joined; it holds no newlines.
                await handler(update, SimpleNamespace(args=body.split()))
                self.assertEqual(dispatch.await_args.args[0].text, expected)

    async def test_skip_saves_the_default_profile_so_messages_dispatch(self) -> None:
        bot = self._bot()
        replies = []

        async def fake_reply(_update, text, **_k):
            replies.append(text)

        update = self._fake_update("/skip", chat_type="private", is_forum=False, is_topic_message=False, thread_id=None)
        dispatch = AsyncMock()
        with patch("conveyor.entrypoints.bot.settings", self.settings), patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                patch("conveyor.entrypoints.bot._reply", fake_reply), patch("conveyor.entrypoints.bot.dispatch", dispatch), \
                patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
            await bot.onboard_cancel(update, SimpleNamespace(user_data={}))
            update.effective_message.text = "你好"
            await bot.text_cmd(update, SimpleNamespace())
        self.assertEqual(replies, ["Onboarding 取消。继续用 .env 默认值。"])
        dispatch.assert_awaited_once()
        self.assertEqual(dispatch.await_args.args[0].text, "你好")

    async def test_skip_leaves_env_authoritative(self) -> None:
        bot = self._bot()
        update = self._fake_update("/skip", chat_type="private", is_forum=False, is_topic_message=False, thread_id=None)
        env = {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_ALLOWED_USER_ID": "12345",
            "CODEX_WORKSPACE_ROOT": str(self.settings.codex_workspace_root),
            "CODEX_TASK_ROOT": str(self.settings.codex_task_root),
            "CODEX_MEMORY_ROOT": str(self.settings.codex_memory_root),
            "OPERATOR_STYLE": "terse",
        }
        with patch("conveyor.entrypoints.bot.settings", self.settings), \
                patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                patch("conveyor.entrypoints.bot._reply", AsyncMock()), \
                patch.dict(os.environ, env):
            await bot.onboard_cancel(update, SimpleNamespace(user_data={}))
            # /skip must not freeze the .env values it saw into operator.json.
            self.assertEqual(load_operator_profile(self.settings.codex_memory_root), {})
            os.environ["OPERATOR_STYLE"] = "detailed"
            self.assertEqual(load_settings("/nonexistent").operator_style, "detailed")

    async def test_multi_line_memo_stays_one_bullet(self) -> None:
        """/memo keeps its newlines, but MEMORY.md is line-based: the note
        must land as a single bullet, dedup, and move whole."""
        from handlers.memo import handle_memo
        from runner import CodexRunner
        from tests.test_computer_dispatch import FakePort, _msg

        body = "部署步骤\n先停服务\n## 注意\n再重启"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        worktree = Path(tmp.name) / "wt"
        worktree.mkdir()
        runner = CodexRunner(replace(
            self.settings,
            codex_task_root=Path(tmp.name) / "tasks",
            codex_workspace_root=Path(tmp.name) / "ws",
        ))

        async def fake_classify(_text: str) -> str:
            return "unfiled"

        replies: list[str] = []
        port = FakePort()

        async def collect(_msg, text):
            replies.append(text)
            return "ph"

        port.reply = collect
        with patch.object(runner, "_ensure_today_worktree", AsyncMock(return_value=worktree)), \
                patch.object(runner, "classify_memo", fake_classify):
            await handle_memo(_msg(""), port, runner, text=f"记 {body}")
            await handle_memo(_msg(""), port, runner, text=f"记 {body}")
            await handle_memo(_msg(""), port, runner, text="记 另一条")
        memory = (worktree / "MEMORY.md").read_text(encoding="utf-8")
        self.assertTrue(replies[1].startswith("已存在"), replies)
        self.assertEqual(memory.count("- 部署步骤"), 1, memory)
        # A pasted "## " line stays inside the bullet, not a heading.
        self.assertNotIn("\n## 注意", memory)
        self.assertIn("再重启", runner._extract_section(memory, "unfiled"))

        async def to_convention(text: str) -> str:
            return "convention" if "部署" in text else "unfiled"

        with patch.object(runner, "classify_memo", to_convention):
            moved, count = await runner.reclassify_unfiled(memory)
        self.assertEqual(count, 1)
        self.assertIn("## convention\n- 部署步骤 先停服务 ## 注意 再重启", moved)
        self.assertNotIn("先停服务", moved.split("## unfiled")[1])

    async def test_topics_bind_ignores_a_reply_thread_outside_a_forum_topic(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test", "TELEGRAM_ALLOWED_USER_ID": "1001"}):
            from conveyor.entrypoints import bot
        update = self._fake_update("/topics bind Finance", is_forum=False, is_topic_message=False, thread_id=55)
        replies = []

        async def fake_reply(_update, text, **_k):
            replies.append(text)

        with patch("conveyor.entrypoints.bot.settings", self.settings), patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                patch("conveyor.entrypoints.bot._reply", fake_reply), patch("conveyor.channels.telegram_topics.bind_topic") as bind:
            await bot.topics_cmd(update, SimpleNamespace(args=["bind", "Finance"]))
        bind.assert_not_called()
        self.assertTrue(replies and "话题" in replies[-1])

    async def test_sync_forum_topics_creates_and_pins_per_agent_topics(self) -> None:
        next_tid = 100

        async def create_forum_topic(*, chat_id, name, icon_color):
            nonlocal next_tid
            next_tid += 1
            return SimpleNamespace(message_thread_id=next_tid, name=name)

        sent_messages: list[dict] = []
        pinned_messages: list[tuple] = []

        async def send_message(**kwargs):
            mid = 500 + len(sent_messages)
            sent_messages.append({"message_id": mid, **kwargs})
            return SimpleNamespace(message_id=mid)

        async def pin_chat_message(*, chat_id, message_id, disable_notification=True):
            pinned_messages.append((chat_id, message_id, disable_notification))
            return True

        bot = SimpleNamespace(
            create_forum_topic=AsyncMock(side_effect=create_forum_topic),
            send_message=AsyncMock(side_effect=send_message),
            pin_chat_message=AsyncMock(side_effect=pin_chat_message),
        )

        result = await telegram_topics.sync_forum_topics(
            bot, -100998877, "1001", self.settings
        )
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["created"]), 3)
        self.assertEqual(len(pinned_messages), 3)
        self.assertIn("竖排话题栏已同步完成", result["text"])

        # Re-running sync reuses existing topics without creating duplicates.
        second = await telegram_topics.sync_forum_topics(
            bot, -100998877, "1001", self.settings
        )
        self.assertTrue(second["ok"])
        self.assertEqual(len(second["created"]), 0)
        self.assertEqual(len(second["existing"]), 3)

        # Verify each created topic routes to its bound Agent and has isolated context.
        finance_topic = next(item for item in result["created"] if item["agent_name"] == "Finance")
        coder_topic = next(item for item in result["created"] if item["agent_name"] == "Coder")

        upd_fin = self._fake_update("本月信用卡账单是多少", thread_id=finance_topic["thread_id"])
        msg_fin = telegram_topics.contextualize_inbound(self.settings, inbound_from_update(upd_fin))
        self.assertEqual(msg_fin.chat_id, f"-100998877:topic:{finance_topic['thread_id']}")
        # Routes like a DM, but the real chat type is preserved (supergroup forum).
        self.assertTrue(msg_fin.owner_topic)
        self.assertEqual(msg_fin.chat_type, "group")
        self.assertTrue(msg_fin.mentioned_bot)
        self.assertTrue(routing.authorized(self.settings, msg_fin))
        self.assertEqual(
            routing.bound(self.settings, "telegram", msg_fin.chat_id),
            self.finance["id"],
        )
        self.assertEqual(
            ac.resolve(self.settings, "telegram", msg_fin.chat_id, msg_fin.operator_id).agent_id,
            self.finance["id"],
        )

        upd_cod = self._fake_update("跑一下单元测试", thread_id=coder_topic["thread_id"])
        msg_cod = telegram_topics.contextualize_inbound(self.settings, inbound_from_update(upd_cod))
        self.assertEqual(
            ac.resolve(self.settings, "telegram", msg_cod.chat_id, msg_cod.operator_id).agent_id,
            self.coder["id"],
        )
        self.assertNotEqual(
            ac.history_key(self.settings, "telegram", msg_fin.chat_id, msg_fin.operator_id),
            ac.history_key(self.settings, "telegram", msg_cod.chat_id, msg_cod.operator_id),
        )

    async def test_non_owner_or_unbound_group_topic_not_elevated(self) -> None:
        # Unbound group topic stays group and mentioned_bot=False.
        upd_unbound = self._fake_update("普通群聊消息", thread_id=999)
        msg_unbound = telegram_topics.contextualize_inbound(
            self.settings, inbound_from_update(upd_unbound)
        )
        self.assertEqual(msg_unbound.chat_type, "group")
        self.assertFalse(msg_unbound.mentioned_bot)
        self.assertFalse(msg_unbound.owner_topic)
        self.assertEqual(msg_unbound.chat_id, "-100998877")

        # Bound topic, but non-owner user: never elevated.
        telegram_topics.bind_topic(
            self.settings,
            chat_id=-100998877,
            thread_id=88,
            operator="1001",
            agent_id="Finance",
        )
        upd_stranger = self._fake_update("尝试冒充", user_id=2002, thread_id=88)
        msg_stranger = telegram_topics.contextualize_inbound(
            self.settings, inbound_from_update(upd_stranger)
        )
        self.assertEqual(msg_stranger.chat_type, "group")
        self.assertFalse(msg_stranger.mentioned_bot)
        self.assertFalse(msg_stranger.owner_topic)
        self.assertEqual(msg_stranger.chat_id, "-100998877")

    async def test_bound_group_topic_routes_like_dm_but_stays_a_group(self) -> None:
        """A bound topic in a supergroup forum: DM routing, group privacy."""
        telegram_topics.bind_topic(
            self.settings,
            chat_id=-100998877,
            thread_id=42,
            operator="1001",
            agent_id="Finance",
        )
        upd = self._fake_update("整理一下这个月的预算", thread_id=42)
        msg = telegram_topics.contextualize_inbound(
            self.settings, inbound_from_update(upd)
        )
        # chat_type is preserved: other members read this topic.
        self.assertEqual(msg.chat_type, "group")
        self.assertEqual(msg.chat_id, "-100998877:topic:42")
        self.assertTrue(msg.owner_topic)
        self.assertTrue(msg.mentioned_bot)
        # Still routes to the bound Agent exactly like a DM.
        self.assertTrue(routing.authorized(self.settings, msg))
        self.assertEqual(
            routing.bound(self.settings, "telegram", msg.chat_id),
            self.finance["id"],
        )
        self.assertEqual(
            ac.resolve(self.settings, "telegram", msg.chat_id, msg.operator_id).agent_id,
            self.finance["id"],
        )
        # Private-chat-only privacy guards still see a group.
        self.assertFalse(allowed_for(self.settings, msg))
        self.assertTrue(allowed_for(
            replace(self.settings, long_term_memory_groups=True), msg
        ))
        # A non-owner in the same topic is not elevated, so the group guards
        # below cannot be bypassed by anybody else.
        stranger = telegram_topics.contextualize_inbound(
            self.settings,
            inbound_from_update(self._fake_update("在吗", user_id=2002, thread_id=42)),
        )
        self.assertEqual(stranger.chat_type, "group")
        self.assertFalse(stranger.owner_topic)
        self.assertFalse(routing.authorized(self.settings, stranger))

    async def test_private_chat_topic_keeps_p2p_behaviour(self) -> None:
        """Bot Threaded Mode private chat: scoped like before, chat_type stays p2p."""
        upd = self._fake_update(
            "你好", chat_id=1001, chat_type="private", thread_id=7
        )
        msg = telegram_topics.contextualize_inbound(
            self.settings, inbound_from_update(upd)
        )
        self.assertEqual(msg.chat_id, "1001:topic:7")
        self.assertEqual(msg.chat_type, "p2p")
        self.assertTrue(msg.owner_topic)
        self.assertTrue(msg.mentioned_bot)
        self.assertTrue(routing.authorized(self.settings, msg))
        self.assertTrue(allowed_for(self.settings, msg))

    async def test_outbound_passes_message_thread_id(self) -> None:
        self.assertEqual(split_chat_thread("-100998877:topic:102"), (-100998877, 102))
        self.assertEqual(split_chat_thread("1001"), (1001, None))
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=321))
        )
        port = TelegramChatOutbound(bot, "-100998877:topic:102")
        mid = await port.send_new(
            inbound_from_update(self._fake_update("hi", thread_id=102)),
            "Topic scoped reply",
        )
        self.assertEqual(mid, "321")
        bot.send_message.assert_awaited_once_with(
            chat_id=-100998877,
            text="Topic scoped reply",
            disable_web_page_preview=True,
            message_thread_id=102,
        )

    def _active_agents(self) -> list[dict]:
        return [a for a in self.store.list() if not a.get("archived")]

    def _bind_all(self, agents: list[dict], *, base_tid: int = 200) -> list[int]:
        tids: list[int] = []
        for i, agent in enumerate(agents):
            tid = base_tid + i
            telegram_topics.bind_topic(
                self.settings,
                chat_id=-100998877,
                thread_id=tid,
                operator="1001",
                agent_id=agent["id"],
            )
            tids.append(tid)
        return tids

    def _make_create(self, *, start: int = 900, delay: float = 0.0) -> AsyncMock:
        state = {"tid": start}

        async def create_forum_topic(*, chat_id, name, icon_color):
            if delay:
                await asyncio.sleep(delay)
            state["tid"] += 1
            return SimpleNamespace(message_thread_id=state["tid"], name=name)

        return AsyncMock(side_effect=create_forum_topic)

    def _make_send(self) -> AsyncMock:
        sent: list[dict] = []

        async def send_message(**kwargs):
            mid = 500 + len(sent)
            sent.append({"message_id": mid, **kwargs})
            return SimpleNamespace(message_id=mid)

        return AsyncMock(side_effect=send_message)

    def _make_pin(self) -> AsyncMock:
        async def pin_chat_message(*, chat_id, message_id, disable_notification=True):
            return True

        return AsyncMock(side_effect=pin_chat_message)

    async def test_dead_topic_binding_is_recreated(self) -> None:
        """A topic the owner deleted in Telegram is unbound and recreated."""
        agents = self._active_agents()
        old_tids = self._bind_all(agents)

        # Sanity: all agents already look bound before the sync runs.
        self.assertEqual(
            {row["agent_id"] for row in telegram_topics.list_topic_bindings(self.settings, -100998877)},
            {a["id"] for a in agents},
        )

        bot = SimpleNamespace(
            create_forum_topic=self._make_create(),
            send_message=self._make_send(),
            pin_chat_message=self._make_pin(),
            send_chat_action=AsyncMock(
                side_effect=BadRequest("Bad Request: message thread not found")
            ),
        )

        result = await telegram_topics.sync_forum_topics(bot, -100998877, "1001", self.settings)
        self.assertTrue(result["ok"])
        # Every dead binding is dropped and a fresh topic created for it.
        self.assertEqual(len(result["created"]), len(agents))
        self.assertEqual(len(result["existing"]), 0)
        self.assertEqual(bot.create_forum_topic.await_count, len(agents))

        # The old (dead) thread ids are gone and the new ones are stored.
        rows = telegram_topics.list_topic_bindings(self.settings, -100998877)
        new_tids = {row["thread_id"] for row in rows}
        for old in old_tids:
            self.assertNotIn(old, new_tids)
        self.assertEqual(
            {row["agent_id"] for row in rows},
            {a["id"] for a in agents},
        )
        for item in result["created"]:
            self.assertIn(item["thread_id"], new_tids)

    async def test_transient_probe_error_keeps_binding(self) -> None:
        """A non-dead probe error keeps the binding and never creates a topic."""
        agents = self._active_agents()
        old_tids = self._bind_all(agents)

        bot = SimpleNamespace(
            create_forum_topic=self._make_create(),
            send_message=self._make_send(),
            pin_chat_message=self._make_pin(),
            send_chat_action=AsyncMock(side_effect=Exception("network")),
        )

        result = await telegram_topics.sync_forum_topics(bot, -100998877, "1001", self.settings)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["created"]), 0)
        self.assertEqual(len(result["existing"]), len(agents))
        bot.create_forum_topic.assert_not_awaited()

        # Bindings are untouched.
        rows = telegram_topics.list_topic_bindings(self.settings, -100998877)
        self.assertEqual({row["thread_id"] for row in rows}, set(old_tids))

    async def test_healthy_binding_probed_once_and_reused(self) -> None:
        """A live topic is probed exactly once and reused without recreating."""
        agents = self._active_agents()
        self._bind_all(agents)

        bot = SimpleNamespace(
            create_forum_topic=self._make_create(),
            send_message=self._make_send(),
            pin_chat_message=self._make_pin(),
            send_chat_action=AsyncMock(return_value=True),
        )

        result = await telegram_topics.sync_forum_topics(bot, -100998877, "1001", self.settings)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["created"]), 0)
        self.assertEqual(len(result["existing"]), len(agents))
        bot.create_forum_topic.assert_not_awaited()
        # One liveness probe per existing binding.
        self.assertEqual(bot.send_chat_action.await_count, len(agents))

    async def test_concurrent_sync_creates_one_topic_per_agent(self) -> None:
        """Concurrent `/topics` runs are serialized: one topic per agent."""
        agents = self._active_agents()

        bot = SimpleNamespace(
            create_forum_topic=self._make_create(start=1000, delay=0.05),
            send_message=self._make_send(),
            pin_chat_message=self._make_pin(),
            send_chat_action=AsyncMock(return_value=True),
        )

        r1, r2 = await asyncio.gather(
            telegram_topics.sync_forum_topics(bot, -100998877, "1001", self.settings),
            telegram_topics.sync_forum_topics(bot, -100998877, "1001", self.settings),
        )
        # Exactly one topic created per agent across both concurrent runs.
        self.assertEqual(bot.create_forum_topic.await_count, len(agents))
        self.assertEqual(len(r1["created"]) + len(r2["created"]), len(agents))
        # Every agent ends up with exactly one binding.
        rows = telegram_topics.list_topic_bindings(self.settings, -100998877)
        self.assertEqual(len(rows), len(agents))
        self.assertEqual(
            {row["agent_id"] for row in rows},
            {a["id"] for a in agents},
        )

    async def test_non_forum_chat_returns_setup_guide(self) -> None:
        bot = SimpleNamespace(
            create_forum_topic=AsyncMock(side_effect=RuntimeError("Bad Request: the chat is not a forum"))
        )
        res = await telegram_topics.sync_forum_topics(bot, 1001, "1001", self.settings)
        self.assertFalse(res["ok"])
        self.assertIn("竖排话题栏", res["text"])
        self.assertIn("Finance", res["text"])


class TelegramChatOutboundEditProgressTests(unittest.IsolatedAsyncioTestCase):
    def _msg(self, chat_id: str = "-100998877:topic:102"):
        from channel.types import InboundMessage
        return InboundMessage(
            channel="telegram",
            operator_id="1001",
            chat_id=chat_id,
            message_id="1",
            text="hi",
        )

    async def test_edit_progress_targets_split_chat_and_message(self) -> None:
        from conveyor.core.redaction import truncate
        long_text = "a" * 5000
        bot = SimpleNamespace(edit_message_text=AsyncMock(return_value=True))
        port = TelegramChatOutbound(bot, "-100998877:topic:102")
        ok = await port.edit_progress(self._msg(), "42", long_text)
        self.assertTrue(ok)
        bot.edit_message_text.assert_awaited_once_with(
            chat_id=-100998877,
            message_id=42,
            text=truncate(long_text),
            disable_web_page_preview=True,
        )

        plain_bot = SimpleNamespace(edit_message_text=AsyncMock(return_value=True))
        plain_port = TelegramChatOutbound(plain_bot, "1001")
        ok_plain = await plain_port.edit_progress(self._msg("1001"), "9", "updated")
        self.assertTrue(ok_plain)
        plain_bot.edit_message_text.assert_awaited_once_with(
            chat_id=1001,
            message_id=9,
            text="updated",
            disable_web_page_preview=True,
        )

    async def test_edit_progress_treats_not_modified_as_success(self) -> None:
        bot = SimpleNamespace(
            edit_message_text=AsyncMock(side_effect=BadRequest("Message is not modified"))
        )
        port = TelegramChatOutbound(bot, "-100998877:topic:102")
        ok = await port.edit_progress(self._msg(), "42", "same text")
        self.assertTrue(ok)
        bot.edit_message_text.assert_awaited_once_with(
            chat_id=-100998877,
            message_id=42,
            text="same text",
            disable_web_page_preview=True,
        )

    async def test_edit_progress_returns_false_on_error_and_bad_placeholder(self) -> None:
        bot = SimpleNamespace(
            edit_message_text=AsyncMock(side_effect=BadRequest("Message to edit not found"))
        )
        port = TelegramChatOutbound(bot, "-100998877:topic:102")
        self.assertFalse(await port.edit_progress(self._msg(), "42", "text"))
        bot.edit_message_text.assert_awaited_once()

        bot.edit_message_text.reset_mock()
        self.assertFalse(await port.edit_progress(self._msg(), "", "text"))
        self.assertFalse(await port.edit_progress(self._msg(), "not-a-number", "text"))
        bot.edit_message_text.assert_not_awaited()

    async def test_deliver_final_shows_answer_once_on_edit_success_and_failure(self) -> None:
        from handlers.chat import _deliver_final
        msg = self._msg()
        answer = "Final answer"

        ok_bot = SimpleNamespace(
            edit_message_text=AsyncMock(return_value=True),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
        )
        ok_port = TelegramChatOutbound(ok_bot, "-100998877:topic:102")
        delivered = await _deliver_final(ok_port, msg, "42", answer)
        if not delivered:
            await ok_port.send_new(msg, answer)
        self.assertTrue(delivered)
        ok_bot.edit_message_text.assert_awaited_once_with(
            chat_id=-100998877,
            message_id=42,
            text=answer,
            disable_web_page_preview=True,
        )
        ok_bot.send_message.assert_not_awaited()

        fail_bot = SimpleNamespace(
            edit_message_text=AsyncMock(side_effect=BadRequest("Message to edit not found")),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
        )
        fail_port = TelegramChatOutbound(fail_bot, "-100998877:topic:102")
        delivered = await _deliver_final(fail_port, msg, "42", answer)
        if not delivered:
            await fail_port.send_new(msg, answer)
        self.assertFalse(delivered)
        fail_bot.edit_message_text.assert_awaited_once()
        fail_bot.send_message.assert_awaited_once_with(
            chat_id=-100998877,
            text=answer,
            disable_web_page_preview=True,
            message_thread_id=102,
        )


if __name__ == "__main__":
    unittest.main()
