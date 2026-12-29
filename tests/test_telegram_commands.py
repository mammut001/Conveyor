"""Tests for bot.py command forwarding, @BotName handling, and /memory v2 routing."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.ext import CommandHandler

from conveyor.core.config import Settings
from handlers.commands import COMMAND_TABLE, parse_command


def _settings(root: Path, *, memory_v2_enabled: bool = False) -> Settings:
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
        ),
        memory_v2_enabled=memory_v2_enabled,
    )


def _fake_update(
    text: str,
    *,
    user_id: int = 1001,
    chat_id: int = -100998877,
    chat_type: str = "supergroup",
    bot_username: str | None = "ConveyorBot",
):
    user = SimpleNamespace(id=user_id, full_name="Owner", username="owner")
    chat = SimpleNamespace(id=chat_id, type=chat_type, is_forum=False)
    msg = SimpleNamespace(
        message_id=777,
        text=text,
        caption=None,
        from_user=user,
        chat=chat,
        is_topic_message=False,
        message_thread_id=None,
        reply_to_message=None,
        quote=None,
        external_reply=None,
        photo=None,
        document=None,
        entities=(),
        caption_entities=(),
        reply_text=AsyncMock(),
    )
    bot = SimpleNamespace(username=bot_username, id=999999)
    return SimpleNamespace(
        effective_user=user,
        effective_chat=chat,
        effective_message=msg,
        get_bot=lambda: bot,
    )


def _bot():
    with patch.dict(os.environ, {
        "TELEGRAM_BOT_TOKEN": "test",
        "TELEGRAM_ALLOWED_USER_ID": "1001",
    }):
        from conveyor.entrypoints import bot
    return bot


class TelegramCommandsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = _settings(self.root)
        self.bot = _bot()

    def test_forwarded_commands_exist_in_table_and_register_once(self) -> None:
        plain = self.bot._PLAIN_COMMANDS
        arg = self.bot._ARG_COMMANDS
        all_names = plain + arg
        self.assertEqual(len(all_names), len(set(all_names)))
        for name in all_names:
            self.assertIn(name, COMMAND_TABLE)

        fake_app = MagicMock()
        fake_app.run_polling = MagicMock()
        builder = MagicMock()
        for method in (
            "application_class", "token", "connect_timeout", "read_timeout",
            "write_timeout", "pool_timeout", "get_updates_connect_timeout",
            "get_updates_read_timeout", "post_init", "post_shutdown",
        ):
            getattr(builder, method).return_value = builder
        builder.build.return_value = fake_app

        with patch.object(self.bot.Application, "builder", return_value=builder):
            self.bot.main()

        registered: dict[str, list] = {}
        for call in fake_app.add_handler.call_args_list:
            handler = call.args[0]
            if isinstance(handler, CommandHandler):
                for cmd in handler.commands:
                    registered.setdefault(cmd, []).append(handler.callback)

        for name in plain:
            self.assertEqual(registered.get(name), [self.bot.plain_command_cmd])
        for name in arg:
            self.assertEqual(registered.get(name), [self.bot.generic_command_cmd])

    def test_own_command_text_helper(self) -> None:
        fn = self.bot._own_command_text
        self.assertEqual(fn("/jobs 5", "ConveyorBot"), "/jobs 5")
        self.assertEqual(fn("/jobs@ConveyorBot 5", "ConveyorBot"), "/jobs 5")
        self.assertEqual(fn("/JOBS@conveyorbot 5", "ConveyorBot"), "/JOBS 5")
        self.assertEqual(
            fn("/fix@ConveyorBot first\n    indented\n  next", "ConveyorBot"),
            "/fix first\n    indented\n  next",
        )
        self.assertEqual(fn("/run email@example.com", "ConveyorBot"), "/run email@example.com")
        self.assertIsNone(fn("/tools@OtherBot", "ConveyorBot"))
        self.assertEqual(fn("/tools@OtherBot foo", ""), "/tools foo")

    async def test_jobs_variants_parse_to_jobs_5(self) -> None:
        for raw in ("/jobs 5", "/jobs@ConveyorBot 5", "/JOBS@conveyorbot 5"):
            update = _fake_update(raw)
            dispatch = AsyncMock()
            with self.subTest(raw=raw), \
                    patch("conveyor.entrypoints.bot.settings", self.settings), \
                    patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                    patch("conveyor.entrypoints.bot.dispatch", dispatch), \
                    patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
                await self.bot.generic_command_cmd(update, SimpleNamespace())
            inbound = dispatch.await_args.args[0]
            self.assertEqual(parse_command(inbound.text), ("jobs", "5"))

    async def test_catch_all_strips_own_bot_name(self) -> None:
        update = _fake_update("/load@ConveyorBot")
        dispatch = AsyncMock()
        with patch("conveyor.entrypoints.bot.settings", self.settings), \
                patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                patch("conveyor.entrypoints.bot.dispatch", dispatch), \
                patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
            await self.bot.generic_command_cmd(update, SimpleNamespace())
        inbound = dispatch.await_args.args[0]
        self.assertEqual(parse_command(inbound.text), ("load", ""))

    async def test_other_bot_command_dispatches_nothing_and_sends_nothing(self) -> None:
        for handler, raw in (
            (self.bot.generic_command_cmd, "/tools@OtherBot"),
            (self.bot.plain_command_cmd, "/status@OtherBot"),
        ):
            update = _fake_update(raw, user_id=9999, chat_type="private")
            dispatch = AsyncMock()
            with self.subTest(raw=raw), \
                    patch("conveyor.entrypoints.bot.settings", self.settings), \
                    patch("conveyor.entrypoints.bot.dispatch", dispatch), \
                    patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
                await handler(update, SimpleNamespace())
            dispatch.assert_not_awaited()
            update.effective_message.reply_text.assert_not_awaited()

    async def test_plain_command_drops_extra_args_and_suffix(self) -> None:
        for raw in ("/status extra", "/STATUS@ConveyorBot extra"):
            update = _fake_update(raw)
            dispatch = AsyncMock()
            with self.subTest(raw=raw), \
                    patch("conveyor.entrypoints.bot.settings", self.settings), \
                    patch("conveyor.entrypoints.bot._guard", AsyncMock(return_value=True)), \
                    patch("conveyor.entrypoints.bot.dispatch", dispatch), \
                    patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
                await self.bot.plain_command_cmd(update, SimpleNamespace())
            self.assertEqual(dispatch.await_args.args[0].text, "/status")

    async def test_unauthorized_user_dispatches_nothing(self) -> None:
        for handler, raw in (
            (self.bot.plain_command_cmd, "/status"),
            (self.bot.generic_command_cmd, "/jobs 5"),
        ):
            update = _fake_update(raw, user_id=9999)
            dispatch = AsyncMock()
            with self.subTest(raw=raw), \
                    patch("conveyor.entrypoints.bot.settings", self.settings), \
                    patch("conveyor.entrypoints.bot.dispatch", dispatch), \
                    patch("conveyor.entrypoints.bot.make_outbound", lambda u: None):
                await handler(update, SimpleNamespace())
            dispatch.assert_not_awaited()

    async def test_memory_show_reaches_v2_handler(self) -> None:
        v2_settings = _settings(self.root, memory_v2_enabled=True)
        update = _fake_update("/memory show", chat_type="private")
        replies: list[str] = []

        class FakePort:
            async def reply(self, _msg, text):
                replies.append(text)

        async def fake_v2_handle(_msg, port, _settings, arg):
            await port.reply(_msg, f"v2:{arg}")
            return True

        with patch("conveyor.entrypoints.bot.settings", v2_settings), \
                patch("conveyor.entrypoints.bot.make_outbound", lambda u: FakePort()), \
                patch("handlers.memory_v2_commands.handle", AsyncMock(side_effect=fake_v2_handle)) as v2_handle:
            await self.bot.generic_command_cmd(update, SimpleNamespace())

        v2_handle.assert_awaited_once()
        self.assertEqual(v2_handle.await_args.args[3], "show")
        self.assertEqual(replies, ["v2:show"])

    async def test_memory_date_and_category_reads_journal_section(self) -> None:
        update = _fake_update("/memory 2026-06-03 fact", chat_type="private")
        replies: list[str] = []

        class FakePort:
            async def reply(self, _msg, text):
                replies.append(text)

        fake_runner = SimpleNamespace(
            MEMO_CATEGORIES=("fact", "preference"),
            read_journal=MagicMock(return_value="- sky is blue"),
            read_memory=MagicMock(return_value=""),
        )
        with patch("conveyor.entrypoints.bot.settings", self.settings), \
                patch("conveyor.entrypoints.bot.runner", fake_runner), \
                patch("conveyor.entrypoints.bot.make_outbound", lambda u: FakePort()):
            await self.bot.generic_command_cmd(update, SimpleNamespace())

        fake_runner.read_journal.assert_called_once_with("2026-06-03", "fact")
        self.assertEqual(replies, ["Journal 2026-06-03 · fact\n- sky is blue"])
