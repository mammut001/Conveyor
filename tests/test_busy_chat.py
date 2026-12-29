"""Tests for answering short conversational messages while another chat's job runs."""
from __future__ import annotations

import asyncio
import contextlib
import queue as std_queue
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from channel.types import Attachment, InboundMessage, ReplyContext
from conveyor.agents import agents
from conveyor.agents.agents import AgentStore
from conveyor.core.config import Settings
from conveyor.core.transcript_store import get_transcript_store, session_identity
from conveyor.web.web_chat import run_web_chat
from conveyor.web.web_chat_port import WebChatPort
from handlers.busy_chat import answer_if_busy, is_light_message
from handlers.dispatch import dispatch
from handlers.job_queue import JobQueue, QueueJobState
from handlers.session import append_turn, build_context_prompt, session_path
from runner import CodexRunner
from runner.chat_client import ChatConfig, ChatError


def _settings(root: Path, **overrides) -> Settings:
    base = Settings(
        telegram_bot_token="test-token",
        telegram_allowed_user_id=1,
        lark_allowed_open_id="ou_1",
        codex_workspace_root=root,
        codex_bin="codex",
        codex_task_root=root / "tasks",
        codex_model=None,
        codex_timeout_seconds=30,
        codex_retry_429_delays_seconds=(),
        telegram_progress_seconds=1,
        codex_memory_root=root,
        user_timezone="UTC",
        agents_enabled=True,
        agent_parallel_jobs=1,
        chat_mode="auto",
        chat_api_key="test-key",
        chat_model="test-model",
        chat_base_url="https://api.example.com/v1",
        conveyor_session_enabled=True,
    )
    return replace(base, **overrides)


def _msg(
    text: str,
    *,
    channel: str = "web",
    chat_id: str = "agent-b",
    operator_id: str = "web-console",
    attachments: tuple = (),
    reply_to: ReplyContext | None = None,
) -> InboundMessage:
    return InboundMessage(
        channel=channel,
        operator_id=operator_id,
        chat_id=chat_id,
        message_id="m1",
        text=text,
        chat_type="p2p",
        attachments=attachments,
        reply_to=reply_to,
    )


class _StubPiRunner:
    name = "pi"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.current_job = None
        self.lane = "default"

    def last_text(self) -> str:
        return "SECRET_OTHER_CHAT_JOB_OUTPUT"


class _FakePort:
    handles_transcript_directly = False

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.notices: list[str] = []
        self.job_id = ""

    async def reply(self, _msg, text: str) -> str:
        self.replies.append(text)
        return "ok"

    async def note_queued(self, _msg, text: str) -> None:
        self.notices.append(text)

    def on_job_submitted(self, queued_job) -> None:
        self.job_id = str(getattr(queued_job, "id", "") or "")


def _drain_events(event_q: std_queue.Queue) -> list[tuple[str, dict]]:
    out = []
    while not event_q.empty():
        out.append(event_q.get_nowait())
    return out


class LightMessageTests(unittest.TestCase):
    def test_light_and_non_light_messages(self) -> None:
        plain = _msg("x")
        light = [
            "你好",
            "你好！",
            "hi",
            "Hi",
            "在吗？",
            "谢谢",
            "你是谁？",
        ]
        not_light = [
            "什么是 HTTP 304？",
            "什么是分布式锁",
            "什么是递归？",
            "什么叫幂等",
            "幂等是什么意思",
            "TCP 和 UDP 的区别",
            "TCP跟UDP有什么区别是什么",
            "what is a mutex",
            "what is a mutex?",
            "what are goroutines",
            "what does idempotent mean",
            "difference between TCP and UDP",
            "what is the difference between TCP and UDP",
            "what is running",
            "what is in main.py",
            "main和dev的区别",
            "什么是下一步",
            "什么是明天的安排",
            "好",
            "好的",
            "可以",
            "继续",
            "确认",
            "确认删除",
            "蓝色",
            "看下日志",
            "今天天气怎么样？",
            "今天天气怎么样",
            "服务器卡不卡？",
            "我的提醒有哪些？",
            "刚才那个好了吗？",
            "帮我写首诗",
            "帮我改一下按钮",
            "怎么把按钮改成蓝色",
            "为什么天空是蓝的",
            "为什么失败了",
            "你好，帮我查日志",
            "你好，谢谢",
            "删除 /srv/x",
            "/run hi",
            "x" * 81,
            "你好\n第二行",
            "",
            # Review negatives
            "发邮件告诉小王为什么延期",
            "通知大家为什么停机",
            "优化一下首页，不管怎么做",
            "写份报告说明为什么亏损",
            "记一下为什么选 Postgres",
            "分析一下为什么登录慢",
            "send an email to Bob to explain the delay",
            "check why the build is red",
            "批准，不用解释为什么",
            "好，怎么做你定",
            "怎么都行",
            "选第二个，不管怎么样",
            "停下，怎么回事",
            "go ahead and explain why",
            "为什么",
            "怎么了",
            "怎么样了",
            "第二点是什么意思",
            "你为什么改了首页",
            "磁盘为什么满了",
            "网站为什么打不开",
            "CI 为什么红了",
            "日程是什么",
            "比特币为什么跌了",
            "what is on my calendar",
            "what is the disk usage",
            "what are my reminders",
            # Narrow allow-list boundaries
            "define mutex",
            "HTTP 304是什么",
            "什么是 " + "a" * 31,
            "什么是 A；B",
            "什么是CI",
            "什么是PR",
            "what is the last message",
            "what is on the server",
            "what is my IP",
        ]
        for text in light:
            with self.subTest(light=text):
                self.assertTrue(is_light_message(plain, text))
        for text in not_light:
            with self.subTest(not_light=text):
                self.assertFalse(is_light_message(plain, text))

    def test_attachments_and_quotes_are_never_light(self) -> None:
        att = Attachment(kind="image", ref="f1")
        quote = ReplyContext(text="prev", author="user")
        self.assertFalse(is_light_message(_msg("你好", attachments=(att,)), "你好"))
        self.assertFalse(is_light_message(_msg("你好", reply_to=quote), "你好"))


class WouldWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = _settings(self.root, agent_parallel_jobs=2)
        store = AgentStore(self.settings)
        self.a = store.create({"name": "A"})
        self.b = store.create({"name": "B"})
        self.fa = store.create({"name": "FA", "workspace_path": "/srv/fa"})
        self.fb = store.create({"name": "FB", "workspace_path": "/srv/fb"})
        self.fc = store.create({"name": "FC", "workspace_path": "/srv/fc"})
        self.runner = CodexRunner(self.settings)

    def _msg_for(self, agent: dict) -> InboundMessage:
        return _msg("你好", chat_id=agents.chat_id_for(agent["id"]))

    def _queue(self, limit: int = 2) -> JobQueue:
        s = replace(self.settings, agent_parallel_jobs=limit)
        q = JobQueue(max_length=20)
        q.configure(s, self.runner, recover=False)
        conn = q._get_conn()
        try:
            with conn:
                conn.execute("DELETE FROM queued_jobs")
        finally:
            conn.close()
        return q

    def test_would_wait_cases_limit_1_and_2(self) -> None:
        for limit in (1, 2):
            with self.subTest(limit=limit):
                q = self._queue(limit=limit)
                # Nothing running.
                self.assertFalse(q.would_wait(self._msg_for(self.b), self.runner))

                async def setup_one_running():
                    await q.enqueue("run", "job-a", self._msg_for(self.a), _FakePort(), self.runner)
                    await q.dequeue(require_idle=True)

                asyncio.run(setup_one_running())
                # Another folderless assistant runs in the default lane.
                self.assertTrue(q.would_wait(self._msg_for(self.b), self.runner))
                # Same conversation has a running job -> must queue.
                self.assertFalse(q.would_wait(self._msg_for(self.a), self.runner))

        # Same conversation has a queued job -> must queue.
        q = self._queue(limit=2)

        async def setup_own_queued():
            await q.enqueue("run", "job-a", self._msg_for(self.a), _FakePort(), self.runner)
            await q.dequeue(require_idle=True)
            await q.enqueue("run", "job-b", self._msg_for(self.b), _FakePort(), self.runner)

        asyncio.run(setup_own_queued())
        self.assertFalse(q.would_wait(self._msg_for(self.b), self.runner))

        # Folder assistant with free lane under limit 2 does not wait.
        q2 = self._queue(limit=2)

        async def setup_fa_running():
            await q2.enqueue("run", "job-fa", self._msg_for(self.fa), _FakePort(), self.runner)
            await q2.dequeue(require_idle=True)

        asyncio.run(setup_fa_running())
        self.assertFalse(q2.would_wait(self._msg_for(self.fb), self.runner))

        # Limit reached by other lanes -> waits.
        async def setup_fb_running():
            await q2.enqueue("run", "job-fb", self._msg_for(self.fb), _FakePort(), self.runner)
            await q2.dequeue(require_idle=True)

        asyncio.run(setup_fb_running())
        self.assertTrue(q2.would_wait(self._msg_for(self.fc), self.runner))


class BusyChatFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = _settings(self.root, agent_parallel_jobs=1)
        store = AgentStore(self.settings)
        self.agent_a = store.create({"name": "Alpha"})
        self.agent_b = store.create({"name": "Beta"})
        self.runner = _StubPiRunner(self.settings)
        self.queue = JobQueue(max_length=20)
        self.queue.configure(self.settings, self.runner, recover=False)

    async def _start_job_for_a(self) -> str:
        msg_a = _msg("long task", chat_id=agents.chat_id_for(self.agent_a["id"]))
        ok, _, job = await self.queue.enqueue("run", "long task", msg_a, _FakePort(), self.runner)
        self.assertTrue(ok)
        await self.queue.dequeue(require_idle=True)
        return job.id

    def _rows(self) -> list[tuple[str, str, str]]:
        conn = self.queue._get_conn()
        try:
            return [
                (r["id"], r["state"], r["prompt"])
                for r in conn.execute("SELECT id, state, prompt FROM queued_jobs ORDER BY created_at ASC")
            ]
        finally:
            conn.close()

    def _chat_cfg(self) -> ChatConfig:
        return ChatConfig(base_url="https://api.example.com/v1", api_key="k", model="m", timeout=60)

    async def test_web_chat_answers_once_without_queueing_and_records_turn(self) -> None:
        running_id = await self._start_job_for_a()
        chat_id = agents.chat_id_for(self.agent_b["id"])
        durable = session_identity("web", chat_id, "web-console")
        msg = _msg("你好", chat_id=chat_id)
        event_q: std_queue.Queue = std_queue.Queue()
        port = WebChatPort(event_q, self.settings, durable, prompt="你好")
        seen: dict = {}

        async def fake_complete(cfg, messages, tools=None):
            seen["cfg"] = cfg
            seen["messages"] = messages
            seen["tools"] = tools
            return {"content": "你好！有什么我可以聊的？\n[[CONFIDENCE: high]]"}

        with (
            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
            mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
            mock.patch("runner.chat_client.complete_chat", side_effect=fake_complete),
            mock.patch("handlers.jobs.handle_codex_job", new_callable=mock.AsyncMock) as mock_job,
        ):
            await run_web_chat(msg, port, self.settings, self.runner, "你好")

        events = _drain_events(event_q)
        messages = [data["text"] for name, data in events if name == "message"]
        self.assertEqual(messages, ["你好！有什么我可以聊的？"])
        self.assertEqual(events[-1], ("done", {"outcome": "answered"}))
        mock_job.assert_not_awaited()
        self.assertEqual(self._rows(), [(running_id, QueueJobState.RUNNING.value, "long task")])

        # Transcript stores question and answer once each, and context sees the turn.
        turns = get_transcript_store(self.settings).messages(durable)
        self.assertEqual([(t["role"], t["content"]) for t in turns], [
            ("user", "你好"),
            ("assistant", "你好！有什么我可以聊的？"),
        ])
        ctx = build_context_prompt(self.settings, msg)
        self.assertIn("你好", ctx)
        self.assertIn("你好！有什么我可以聊的？", ctx)

        # No tools, 10s timeout, agent name included, no other chat's last job text.
        self.assertIsNone(seen["tools"])
        self.assertEqual(seen["cfg"].timeout, 10)
        system = seen["messages"][0]["content"]
        self.assertIn("你在这个对话里的名字是「Beta」。", system)
        self.assertNotIn("SECRET_OTHER_CHAT_JOB_OUTPUT", system)

    async def test_web_chat_fallback_cases_queue_once_without_extra_bubble(self) -> None:
        running_id = await self._start_job_for_a()
        chat_id = agents.chat_id_for(self.agent_b["id"])

        async def slow_complete(_cfg, _messages, tools=None):
            await asyncio.sleep(0.2)
            return {"content": "太慢了\n[[CONFIDENCE: high]]"}

        cases = [
            ("escalate", mock.AsyncMock(return_value={"content": "[[ESCALATE]] needs files"})),
            ("empty", mock.AsyncMock(return_value={"content": "   "})),
            ("low", mock.AsyncMock(return_value={"content": "不太确定\n[[CONFIDENCE: low]]"})),
            ("removed_link", mock.AsyncMock(return_value={"content": "见 https://evil.example\n[[CONFIDENCE: high]]"})),
            ("error", mock.AsyncMock(side_effect=ChatError("boom"))),
            ("timeout", slow_complete),
        ]

        for label, side_effect in cases:
            with self.subTest(case=label):
                # Reset any queued rows from previous subtests.
                conn = self.queue._get_conn()
                try:
                    with conn:
                        conn.execute("DELETE FROM queued_jobs WHERE id != ?", (running_id,))
                finally:
                    conn.close()

                durable = session_identity("web", chat_id, "web-console")
                msg = _msg("你好", chat_id=chat_id)
                event_q: std_queue.Queue = std_queue.Queue()
                port = WebChatPort(event_q, self.settings, durable, prompt="你好")

                timeout_val = 0.05 if label == "timeout" else 10
                with (
                    mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
                    mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
                    mock.patch("runner.chat_client.complete_chat", side_effect=side_effect),
                    mock.patch("handlers.busy_chat.BUSY_CHAT_TIMEOUT_SECONDS", timeout_val),
                    self.assertLogs("handlers.busy_chat", level="WARNING")
                    if label in ("error", "timeout") else contextlib.nullcontext(),
                ):
                    await run_web_chat(msg, port, self.settings, self.runner, "你好")

                events = _drain_events(event_q)
                queued_rows = [r for r in self._rows() if r[0] != running_id]
                self.assertEqual(len(queued_rows), 1)
                self.assertEqual(queued_rows[0][1], QueueJobState.QUEUED.value)
                self.assertEqual(queued_rows[0][2], "你好")
                failures = [data for name, data in events if name == "message" and data.get("failure")]
                self.assertEqual(failures, [])
                msg_texts = [data["text"] for name, data in events if name == "message"]
                self.assertEqual(len(msg_texts), 1)
                self.assertIn("已排队", msg_texts[0])
                self.assertEqual(events[-1], ("done", {"outcome": "queued"}))

    async def test_warning_log_omits_message_text(self) -> None:
        await self._start_job_for_a()
        msg = _msg("你好", chat_id=agents.chat_id_for(self.agent_b["id"]))
        with (
            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
            mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
            mock.patch("runner.chat_client.complete_chat", side_effect=ChatError("fail")),
            self.assertLogs("handlers.busy_chat", level="WARNING") as cm,
        ):
            out = await answer_if_busy(msg, self.settings, self.runner, "你好")
        self.assertIsNone(out)
        self.assertFalse(any("你好" in line for line in cm.output))

    async def test_idle_queue_goes_to_pi_without_chat_call(self) -> None:
        chat_id = agents.chat_id_for(self.agent_b["id"])
        durable = session_identity("web", chat_id, "web-console")
        msg = _msg("你好", chat_id=chat_id)
        port = WebChatPort(std_queue.Queue(), self.settings, durable, prompt="你好")

        with (
            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
            mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
            mock.patch("runner.chat_client.complete_chat", new_callable=mock.AsyncMock) as mock_chat,
            mock.patch("handlers.jobs.handle_codex_job", new_callable=mock.AsyncMock) as mock_job,
        ):
            await run_web_chat(msg, port, self.settings, self.runner, "你好")

        mock_chat.assert_not_awaited()
        mock_job.assert_awaited_once()

    async def test_chat_mode_off_skips_would_wait_and_queues(self) -> None:
        await self._start_job_for_a()
        msg = _msg("你好", chat_id=agents.chat_id_for(self.agent_b["id"]))
        with (
            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
            mock.patch("runner.chat_client.config_from_settings", return_value=None),
            mock.patch.object(self.queue, "would_wait") as mock_wait,
        ):
            out = await answer_if_busy(msg, self.settings, self.runner, "你好")
        self.assertIsNone(out)
        mock_wait.assert_not_called()

    async def test_dispatch_telegram_and_feishu_answer_when_busy_and_run_still_queues(self) -> None:
        running_id = await self._start_job_for_a()
        for channel, operator_id, chat_id in (
            ("telegram", "1", "1"),
            ("feishu", "ou_1", "oc_1"),
        ):
            with self.subTest(channel=channel):
                msg = _msg("你好", channel=channel, operator_id=operator_id, chat_id=chat_id)
                port = _FakePort()
                with (
                    mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
                    mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
                    mock.patch(
                        "runner.chat_client.complete_chat",
                        new=mock.AsyncMock(return_value={"content": "嗨！\n[[CONFIDENCE: high]]"}),
                    ),
                    mock.patch("handlers.session.append_turn") as mock_append,
                    mock.patch("handlers.dispatch.handle_codex_job", new_callable=mock.AsyncMock) as mock_job,
                ):
                    await dispatch(msg, port, self.settings, self.runner)
                self.assertEqual(port.replies, ["嗨！"])
                mock_job.assert_not_awaited()
                mock_append.assert_called_once()
                self.assertEqual(mock_append.call_args.kwargs["kind"], "chat")
                self.assertTrue(mock_append.call_args.kwargs["mirror_transcript"])
                self.assertEqual(self._rows(), [(running_id, QueueJobState.RUNNING.value, "long task")])

        # /run 你好 still queues even while busy.
        run_msg = _msg("/run 你好", channel="telegram", operator_id="1", chat_id="1")
        port = _FakePort()
        with (
            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
            mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
            mock.patch("runner.chat_client.complete_chat", new_callable=mock.AsyncMock) as mock_chat,
        ):
            await dispatch(run_msg, port, self.settings, self.runner)
        mock_chat.assert_not_awaited()
        queued_rows = [r for r in self._rows() if r[0] != running_id]
        self.assertEqual(len(queued_rows), 1)
        self.assertEqual(queued_rows[0][2], "你好")

    def _reset_queued_except(self, running_id: str) -> None:
        conn = self.queue._get_conn()
        try:
            with conn:
                conn.execute("DELETE FROM queued_jobs WHERE id != ?", (running_id,))
        finally:
            conn.close()

    async def test_last_turn_question_or_card_queues_all_messages(self) -> None:
        running_id = await self._start_job_for_a()
        prev_turns = [
            "要继续吗？",
            "Should I proceed?",
            "[已发按钮卡，还没点：开始 / 取消]\n准备开始",
            "[已发数字选项，还没选：1. 开始 / 2. 取消；发别的话后这些选项失效]\n选一个",
            "等你确认：在待处理里批准后才会写进项目。",
            "已拒绝这次操作",
        ]
        for prev_assistant in prev_turns:
            with self.subTest(prev=prev_assistant):
                self._reset_queued_except(running_id)
                chat_id = agents.chat_id_for(self.agent_b["id"])
                msg = _msg("谢谢", chat_id=chat_id)
                session_path(self.settings, msg).unlink(missing_ok=True)
                append_turn(self.settings, msg, "prev", prev_assistant, kind="chat", mirror_transcript=False)
                with (
                    mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
                    mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
                    mock.patch(
                        "runner.chat_client.complete_chat",
                        new=mock.AsyncMock(return_value={"content": "不客气。\n[[CONFIDENCE: high]]"}),
                    ) as mock_chat,
                ):
                    out = await answer_if_busy(msg, self.settings, self.runner, "谢谢")
                    concept = await answer_if_busy(msg, self.settings, self.runner, "什么是 HTTP 304")
                self.assertIsNone(out)
                self.assertIsNone(concept)
                mock_chat.assert_not_awaited()

    async def test_guard_3_and_4_flow_on_web_and_dispatch(self) -> None:
        running_id = await self._start_job_for_a()
        # Guard 3 (last turn asks question / has card) -> greeting queues once on web and dispatch.
        for surface in ("web", "dispatch"):
            with self.subTest(guard="last_turn_card", surface=surface):
                self._reset_queued_except(running_id)
                if surface == "web":
                    chat_id = agents.chat_id_for(self.agent_b["id"])
                    msg = _msg("你好", chat_id=chat_id)
                    append_turn(
                        self.settings, msg, "建项目",
                        "[已发按钮卡，还没点：开始 / 取消]\n准备开始",
                        kind="action_card", mirror_transcript=False,
                    )
                    durable = session_identity("web", chat_id, "web-console")
                    event_q: std_queue.Queue = std_queue.Queue()
                    port = WebChatPort(event_q, self.settings, durable, prompt="你好")
                    with (
                        mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
                        mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
                        mock.patch("runner.chat_client.complete_chat", new_callable=mock.AsyncMock) as mock_chat,
                    ):
                        await run_web_chat(msg, port, self.settings, self.runner, "你好")
                    mock_chat.assert_not_awaited()
                    events = _drain_events(event_q)
                    msg_texts = [d["text"] for n, d in events if n == "message"]
                    self.assertEqual(len(msg_texts), 1)
                    self.assertIn("已排队", msg_texts[0])
                    self.assertEqual(events[-1], ("done", {"outcome": "queued"}))
                else:
                    msg = _msg("你好", channel="telegram", operator_id="1", chat_id="tg-g3")
                    append_turn(
                        self.settings, msg, "问一下", "要删除吗？",
                        kind="chat", mirror_transcript=False,
                    )
                    port = _FakePort()
                    with (
                        mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
                        mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
                        mock.patch("runner.chat_client.complete_chat", new_callable=mock.AsyncMock) as mock_chat,
                    ):
                        await dispatch(msg, port, self.settings, self.runner)
                    mock_chat.assert_not_awaited()
                    self.assertEqual(port.replies, [])
                    self.assertEqual(len(port.notices), 1)
                    self.assertIn("已排队", port.notices[0])
                queued = [r for r in self._rows() if r[0] != running_id]
                self.assertEqual(len(queued), 1)
                self.assertEqual(queued[0][1], QueueJobState.QUEUED.value)

        # Guard 4 (answer claims or promises an action) -> rejected and queued once on web and dispatch.
        claim_replies = [
            "已记下这件事。\n[[CONFIDENCE: high]]",
            "我已经安排好了。\n[[CONFIDENCE: high]]",
            "马上处理。\n[[CONFIDENCE: high]]",
            "这就去修改。\n[[CONFIDENCE: high]]",
            "我来帮你查。\n[[CONFIDENCE: high]]",
            "正在创建。\n[[CONFIDENCE: high]]",
            "稍后通知你。\n[[CONFIDENCE: high]]",
            "我会发送邮件。\n[[CONFIDENCE: high]]",
            "I've noted that.\n[[CONFIDENCE: high]]",
            "I'll handle it.\n[[CONFIDENCE: high]]",
            "I have started the task.\n[[CONFIDENCE: high]]",
            "I have sent the report.\n[[CONFIDENCE: high]]",
            "I have scheduled it.\n[[CONFIDENCE: high]]",
            "I have done that.\n[[CONFIDENCE: high]]",
        ]
        for surface in ("web", "dispatch"):
            for reply_text in claim_replies:
                with self.subTest(guard="action_claim", surface=surface, reply=reply_text):
                    self._reset_queued_except(running_id)
                    if surface == "web":
                        chat_id = agents.chat_id_for(self.agent_b["id"])
                        msg = _msg("你好", chat_id=chat_id)
                        session_path(self.settings, msg).unlink(missing_ok=True)
                        durable = session_identity("web", chat_id, "web-console")
                        event_q = std_queue.Queue()
                        port = WebChatPort(event_q, self.settings, durable, prompt="你好")
                        with (
                            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
                            mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
                            mock.patch(
                                "runner.chat_client.complete_chat",
                                new=mock.AsyncMock(return_value={"content": reply_text}),
                            ),
                        ):
                            await run_web_chat(msg, port, self.settings, self.runner, "你好")
                        events = _drain_events(event_q)
                        msg_texts = [d["text"] for n, d in events if n == "message"]
                        self.assertEqual(len(msg_texts), 1)
                        self.assertIn("已排队", msg_texts[0])
                        self.assertEqual(events[-1], ("done", {"outcome": "queued"}))
                    else:
                        msg = _msg("你好", channel="telegram", operator_id="1", chat_id="tg-g4")
                        port = _FakePort()
                        with (
                            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
                            mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
                            mock.patch(
                                "runner.chat_client.complete_chat",
                                new=mock.AsyncMock(return_value={"content": reply_text}),
                            ),
                        ):
                            await dispatch(msg, port, self.settings, self.runner)
                        self.assertEqual(port.replies, [])
                        self.assertEqual(len(port.notices), 1)
                        self.assertIn("已排队", port.notices[0])
                    queued = [r for r in self._rows() if r[0] != running_id]
                    self.assertEqual(len(queued), 1)
                    self.assertEqual(queued[0][1], QueueJobState.QUEUED.value)

    async def test_unknown_assistant_greeting_denied_when_agent_context_on(self) -> None:
        running_id = await self._start_job_for_a()
        chat_id = "agent-unknown"
        durable = session_identity("web", chat_id, "web-console")
        msg = _msg("你好", chat_id=chat_id)
        event_q: std_queue.Queue = std_queue.Queue()
        port = WebChatPort(event_q, self.settings, durable, prompt="你好")

        with (
            mock.patch.dict("os.environ", {"CONVEYOR_NAMED_AGENTS": "1", "CONVEYOR_AGENT_CONTEXT": "1"}),
            mock.patch("handlers.job_queue.get_job_queue", return_value=self.queue),
            mock.patch("runner.chat_client.config_from_settings", return_value=self._chat_cfg()),
            mock.patch("runner.chat_client.complete_chat", new_callable=mock.AsyncMock) as mock_chat,
            mock.patch("handlers.jobs.handle_codex_job", new_callable=mock.AsyncMock) as mock_job,
        ):
            await run_web_chat(msg, port, self.settings, self.runner, "你好")
            with self.assertLogs("handlers.busy_chat", level="WARNING"):
                out = await answer_if_busy(msg, self.settings, self.runner, "你好")

        mock_chat.assert_not_awaited()
        mock_job.assert_not_awaited()
        self.assertIsNone(out)
        events = _drain_events(event_q)
        messages = [data["text"] for name, data in events if name == "message"]
        self.assertEqual(messages, ["agent identity denied"])
        self.assertEqual(self._rows(), [(running_id, QueueJobState.RUNNING.value, "long task")])


if __name__ == "__main__":
    unittest.main()
