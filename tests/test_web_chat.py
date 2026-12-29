from __future__ import annotations

import asyncio
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from channel.types import InboundMessage
from handlers.job_queue import JobQueue
from handlers.tools.confirm import clear_all_pending, create_pending
from conveyor.entrypoints.web_console import WebConsoleHandler, WebConsoleServer
from conveyor.web.web_control import WebControl

TOKEN = "test-token-0123456789-abcdefghijklmnopqrstuvwxyz"


def parse_sse_events(raw_bytes: bytes) -> list[tuple[str, dict]]:
    text = raw_bytes.decode("utf-8")
    frames = text.split("\n\n")
    events = []
    for frame in frames:
        if not frame.strip():
            continue
        event_name = ""
        data_str = ""
        for line in frame.split("\n"):
            if line.startswith("event: "):
                event_name = line[len("event: "):].strip()
            elif line.startswith("data: "):
                data_str = line[len("data: "):]
        if event_name and data_str:
            try:
                events.append((event_name, json.loads(data_str)))
            except json.JSONDecodeError:
                pass
    return events


class WebChatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        td = Path(cls.temp_dir.name)
        cls.settings = SimpleNamespace(
            codex_memory_root=td,
            codex_task_root=td,
            chat_mode="auto",
            chat_provider="custom",
            chat_model="test-model",
            chat_base_url="https://api.example.com/v1",
            chat_api_key="test-key",
            conveyor_chat_mode="auto",
            conveyor_chat_provider="custom",
            conveyor_chat_model="test-model",
            conveyor_chat_base_url="https://api.example.com/v1",
            conveyor_chat_api_key="test-key",
            chat_history_turns=5,
            chat_tools_enabled=True,
            chat_tool_max_steps=3,
            web_search_backend="disabled",
        )
        cls.queue = JobQueue()
        cls.queue.configure(cls.settings, runner=None, recover=False)
        cls.control = WebControl(cls.settings, runner=None, queue=cls.queue)

        cls.loop = asyncio.new_event_loop()
        cls.loop_thread = threading.Thread(target=cls.loop.run_forever, daemon=True)
        cls.loop_thread.start()

        cls.server = WebConsoleServer(
            ("127.0.0.1", 0), WebConsoleHandler,
            control=cls.control, loop=cls.loop, token=TOKEN,
        )
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.loop.call_soon_threadsafe(cls.loop.stop)
        cls.loop_thread.join(timeout=2)
        cls.server_thread.join(timeout=2)
        cls.temp_dir.cleanup()

    def setUp(self):
        clear_all_pending()
        self.settings.chat_mode = "auto"
        self.settings.chat_api_key = "test-key"
        self.settings.conveyor_chat_mode = "auto"
        self.settings.conveyor_chat_api_key = "test-key"
        self.settings.chat_tools_enabled = True

    def request(self, method, path, body=None, authorized=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["Authorization"] = f"Bearer {TOKEN}"
        if method in ("POST", "PUT", "PATCH") and body is None:
            body = {}
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            payload = raw
        return response.status, payload

    def request_sse(self, path, body, authorized=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["Authorization"] = f"Bearer {TOKEN}"
        data = json.dumps(body).encode()
        conn.request("POST", path, body=data, headers=headers)
        response = conn.getresponse()
        events = []
        current_event = ""
        current_data = ""
        while True:
            line = response.readline().decode("utf-8")
            if not line:
                break
            line_str = line.rstrip("\r\n")
            if not line_str:
                if current_event and current_data:
                    try:
                        events.append((current_event, json.loads(current_data)))
                    except json.JSONDecodeError:
                        pass
                    if current_event == "done":
                        break
                    current_event = ""
                    current_data = ""
                continue
            if line_str.startswith("event: "):
                current_event = line_str[len("event: "):].strip()
            elif line_str.startswith("data: "):
                current_data = line_str[len("data: "):]
        conn.close()
        return response.status, events

    def test_auth_required(self):
        status, _ = self.request("POST", "/api/chat", {"message": "hi"}, authorized=False)
        self.assertEqual(status, 401)
        status, _ = self.request("GET", "/api/chat/history?session_id=foo", authorized=False)
        self.assertEqual(status, 401)
        status, _ = self.request("POST", "/api/approvals/test/approve", {}, authorized=False)
        self.assertEqual(status, 401)
        status, _ = self.request("POST", "/api/approvals/test/reject", {}, authorized=False)
        self.assertEqual(status, 401)

    def test_non_web_session_rejected(self):
        from unittest import mock
        with mock.patch.object(
            self.control, "resolve_session_identity",
            return_value=("telegram", "12345", "999"),
        ):
            status, body = self.request("POST", "/api/chat", {"message": "hi", "session_id": "tg-session"})
        self.assertEqual(status, 400)
        self.assertIn("web sessions", body.get("error", ""))

    def test_nightly_control_does_not_require_chat_model(self):
        self.settings.chat_mode = "off"
        self.settings.conveyor_chat_mode = "off"
        result={"id":"a"*32,"state":"running","objective":"检查预览","tasks":[]}
        with patch.dict("os.environ",{"CONVEYOR_NIGHTLY_CONTROL":"1"}), patch("conveyor.automation.overnight_chat.client",return_value=result) as client:
            status,events=self.request_sse("/api/chat",{"message":"/nightly_start 检查预览"})
        self.assertEqual(status,200)
        client.assert_called_once_with({"action":"start","objective":"检查预览"})
        self.assertTrue(any(name=="message" and result["id"] in data.get("text","") for name,data in events))

    def test_chat_disabled_409(self):
        self.settings.chat_mode = "off"
        self.settings.conveyor_chat_mode = "off"
        status, body = self.request("POST", "/api/chat", {"message": "hello"})
        self.assertEqual(status, 409)
        self.assertIn("chat tier is disabled", body.get("error", ""))
        self.assertEqual(body.get("code"), "chat_disabled")

    def test_desktop_sentence_runs_the_computer_route(self):
        async def fake_handle(msg, port, runner, settings, route):
            await port.reply(msg, f"tool:{route.tools[0]}")

        ask = AsyncMock()
        with patch("handlers.tools.runner.handle_route", side_effect=fake_handle), patch(
            "handlers.chat.ask_chat", ask,
        ):
            status, events = self.request_sse("/api/chat", {"message": "打开计算器并点 1"})
        self.assertEqual(status, 200)
        ask.assert_not_called()
        messages = [data.get("text", "") for name, data in events if name == "message"]
        self.assertTrue(any("tool:computer.task" in text for text in messages))
        self.assertTrue(any(name == "done" and data.get("outcome") == "answered" for name, data in events))

    def test_main_router_web_chat_sse_uses_human_approval_card(self):
        from conveyor.agents.agents import AgentStore
        from handlers.tools.confirm import get_pending
        import os

        flags = {
            "CONVEYOR_NAMED_AGENTS": "1",
            "CONVEYOR_AGENT_CONTEXT": "1",
            "CONVEYOR_AGENT_MAILBOX": "1",
            "CONVEYOR_AGENT_DELEGATION": "1",
            "CONVEYOR_MAIN_ROUTER": "1",
        }
        # Real POST /api/chat -> run_web_chat -> route -> approval SSE.
        with patch.dict(os.environ, flags), patch.object(
            self.settings, "agents_enabled", True, create=True
        ):
            agent = AgentStore(self.settings).create({
                "name": "Pinger",
                "persona": "Ping response diagnostics",
                "tools_allowlist": [],
            })
            ask = AsyncMock(side_effect=AssertionError(
                "main chat model must not answer an explicit Agent selection"))
            with patch("handlers.chat.ask_chat", ask):
                status, events = self.request_sse(
                    "/api/chat", {"message": "@Pinger say PONG"})
            self.assertEqual(status, 200)
            approvals = [data for event, data in events if event == "approval"]
            self.assertEqual(len(approvals), 1)
            self.assertEqual(approvals[0]["tool_name"], "main.route_delegate")
            self.assertEqual(
                json.loads(approvals[0]["arg"])["to"], agent["id"])
            self.assertEqual(
                json.loads(approvals[0]["arg"])["task"], "say PONG")
            token = approvals[0]["id"]
            self.assertIsNotNone(get_pending(token))
            self.assertEqual(events[-1], ("done", {"outcome": "answered"}))
            ask.assert_not_awaited()
            # The actual Web approval endpoint executes PR4 delegation only
            # after the human confirms. No route decision enqueues by itself.
            with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
                code, decided = self.request(
                    "POST", f"/api/approvals/{token}/approve", {})
            self.assertEqual(code, 200)
            self.assertEqual(decided["status"], "accepted")
            self.assertIn("agent task queued:", decided["result"])

    def test_plain_chat_sse_and_history(self):
        self.settings.chat_tools_enabled = False

        async def fake_stream_chat(_config, _messages):
            yield "Hello "
            yield "from "
            yield "Conveyor!"

        with patch("runner.chat_client.stream_chat", side_effect=fake_stream_chat):
            status, events = self.request_sse("/api/chat", {"message": "Hi there"})

        self.assertEqual(status, 200)
        self.assertTrue(len(events) >= 2)
        event_names = [e[0] for e in events]
        self.assertEqual(event_names[0], "session")
        session_id = events[0][1]["session_id"]
        self.assertTrue(session_id.startswith("web:web-console:webchat-"))

        self.assertEqual(event_names[-1], "done")
        self.assertEqual(events[-1][1]["outcome"], "answered")

        # Check message event
        msg_events = [e[1] for e in events if e[0] == "message"]
        self.assertTrue(len(msg_events) >= 1)
        self.assertEqual(msg_events[0]["text"], "Hello from Conveyor!")

        # Check history endpoint
        status, history_body = self.request("GET", f"/api/chat/history?session_id={session_id}")
        self.assertEqual(status, 200)
        self.assertEqual(history_body["session_id"], session_id)
        messages = history_body["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[0]["text"], "Hi there")
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["text"], "Hello from Conveyor!")

    def test_answer_starting_with_a_progress_emoji_is_an_answer(self):
        self.settings.chat_tools_enabled = False

        async def fake_stream_chat(_config, _messages):
            yield "🔧 先断电，再拧螺丝。"

        with patch("runner.chat_client.stream_chat", side_effect=fake_stream_chat):
            status, events = self.request_sse("/api/chat", {"message": "怎么换灯泡"})

        self.assertEqual(status, 200)
        answers = [e[1]["text"] for e in events if e[0] == "message"]
        self.assertEqual(answers, ["🔧 先断电，再拧螺丝。"])
        session_id = events[0][1]["session_id"]
        _, history_body = self.request("GET", f"/api/chat/history?session_id={session_id}")
        self.assertEqual(
            [m["text"] for m in history_body["messages"]], ["怎么换灯泡", "🔧 先断电，再拧螺丝。"],
        )

    def _web_port(self, chat_id, prompt, settings=None):
        import asyncio
        import queue as _queue
        from conveyor.web.web_chat import WebChatPort

        settings = settings or self.settings
        port = WebChatPort(_queue.Queue(), settings, f"web:web-console:{chat_id}", prompt=prompt)
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id=chat_id,
                             message_id=None, text=prompt)
        return port, msg

    @staticmethod
    def _drain(port):
        events = []
        while not port.queue.empty():
            events.append(port.queue.get_nowait())
        return events

    def _saved(self, chat_id):
        _, body = self.request("GET", f"/api/chat/history?session_id=web:web-console:{chat_id}")
        return [(m["role"], m["text"]) for m in body["messages"]]

    def _saved_directly(self, session_id):
        from conveyor.core.transcript_store import get_transcript_store

        return [(m["role"], m["content"])
                for m in get_transcript_store(self.settings).messages(session_id)]

    def test_multiline_tool_progress_line_is_a_status_not_the_answer(self):
        """A grep pattern can hold newlines; the answer after it is what history keeps."""
        import asyncio

        port, msg = self._web_port("multiline-progress", "找一下 foo")
        asyncio.run(port.edit_progress(msg, port.placeholder_id, "🔧 grep: def foo\n    return"))
        asyncio.run(port.deliver_final(msg, port.placeholder_id, "真正的答案"))

        self.assertEqual(self._drain(port), [
            ("status", {"text": "🔧 grep: def foo\n    return"}),
            ("message", {"text": "真正的答案"}),
        ])
        self.assertEqual(self._saved("multiline-progress"),
                         [("user", "找一下 foo"), ("assistant", "真正的答案")])

    def _run_job_turn(self, answer, chat_id, progress_mode="compact", prose=None):
        import asyncio
        from types import SimpleNamespace as _NS

        from handlers.jobs import _execute_codex_job
        from runner import JobMode, JobState

        settings = _NS(
            codex_memory_root=self.settings.codex_memory_root,
            conveyor_progress_mode=progress_mode,
            conveyor_session_enabled=False,
            conveyor_max_jobs_per_hour=100,
            conveyor_max_pending_jobs=10,
            chat_history_turns=5,
            agent_parallel_jobs=1,
        )
        port, msg = self._web_port(chat_id, "重启服务", settings)
        job = _NS(id="job-final", state=JobState.COMPLETED, summary=answer,
                  error=None, last_event=None, mode=JobMode.RUN)

        class StubRunner:
            name = "codex"

            def __init__(self):
                self.settings = settings
                self.current_job = None

            async def start(self, _mode, _prompt, on_progress, **_options):
                await on_progress("⏳ 收到，处理中...")
                if prose:
                    await on_progress(prose)
                await on_progress(answer)
                return job

        queue = JobQueue(max_length=10)
        queue.configure(settings, runner=None, recover=False)
        with patch("handlers.job_queue.get_job_queue", return_value=queue):
            asyncio.run(_execute_codex_job(msg, port, StubRunner(), JobMode.RUN, "重启服务"))
        return self._drain(port)

    def _run_quota_retry_turn(self, answer, chat_id, progress_mode="compact"):
        """The first worker runs out of quota; the second worker's answer must land."""
        import asyncio
        from types import SimpleNamespace as _NS

        from handlers.jobs import _execute_codex_job
        from runner import JobMode, JobState
        from runner.pooled import PooledRunner

        settings = _NS(
            codex_memory_root=self.settings.codex_memory_root,
            conveyor_progress_mode=progress_mode,
            conveyor_session_enabled=False,
            conveyor_max_jobs_per_hour=100,
            conveyor_max_pending_jobs=10,
            chat_history_turns=5,
            agent_parallel_jobs=1,
            workers_enabled=True,
        )
        port, msg = self._web_port(chat_id, "重启服务", settings)
        failed = _NS(id="job-w1", state=JobState.FAILED, summary=None, error="quota",
                     last_event=None, mode=JobMode.RUN)
        done = _NS(id="job-w2", state=JobState.COMPLETED, summary=answer, error=None,
                   last_event=None, mode=JobMode.RUN)

        class StubPooled(PooledRunner):
            def __init__(self):
                self.settings = settings
                self.starts = 0

            async def handle_job_failure(self, job):
                return ("W1", 429)

            async def has_job_changes(self, job):
                return False

            async def peek_next_worker(self):
                return {"label": "W2"}

            async def start(self, _mode, _prompt, on_progress, **_options):
                self.starts += 1
                await on_progress("⏳ 收到，处理中...")
                if self.starts == 1:
                    return failed
                await on_progress("我先看看代码。")
                return done

        queue = JobQueue(max_length=10)
        queue.configure(settings, runner=None, recover=False)
        with patch("handlers.job_queue.get_job_queue", return_value=queue):
            asyncio.run(_execute_codex_job(msg, port, StubPooled(), JobMode.RUN, "重启服务"))
        return self._drain(port)

    def test_quota_retry_notice_does_not_hide_the_retried_answer(self):
        for mode in ("compact", "verbose"):
            with self.subTest(mode=mode):
                chat_id = f"quota-retry-{mode}"
                events = self._run_quota_retry_turn("真正的答案", chat_id, progress_mode=mode)
                self.assertIn(("message", {"text": "当前执行者额度用完，已换用 W2 重试"}), events)
                self.assertEqual(events[-1], ("message", {"text": "真正的答案"}), events)
                saved = self._saved(chat_id)
                self.assertEqual(saved[0], ("user", "重启服务"))
                self.assertEqual(saved[-1], ("assistant", "真正的答案"))

    def test_verbose_prose_line_does_not_hide_the_answer(self):
        events = self._run_job_turn("真正的答案", "verbose-prose", progress_mode="verbose",
                                    prose="我先看看代码。")
        self.assertEqual(events[-1], ("message", {"text": "真正的答案"}), events)
        self.assertEqual(self._saved("verbose-prose"),
                         [("user", "重启服务"), ("assistant", "真正的答案")])

    def _run_job_with_port(self, port, msg, job, progress_lines, *, progress_mode="verbose"):
        import asyncio
        from types import SimpleNamespace as _NS

        from handlers.jobs import _execute_codex_job
        from runner import JobMode

        settings = _NS(
            codex_memory_root=self.settings.codex_memory_root,
            conveyor_progress_mode=progress_mode,
            conveyor_session_enabled=True,
            conveyor_max_jobs_per_hour=100,
            conveyor_max_pending_jobs=10,
            chat_history_turns=5,
            agent_parallel_jobs=1,
        )

        class StubRunner:
            name = "codex"

            def __init__(self):
                self.settings = settings
                self.current_job = None

            async def start(self, _mode, _prompt, on_progress, **_options):
                for line in progress_lines:
                    await on_progress(line)
                return job

        queue = JobQueue(max_length=10)
        queue.configure(settings, runner=None, recover=False)
        with patch("handlers.job_queue.get_job_queue", return_value=queue):
            asyncio.run(_execute_codex_job(msg, port, StubRunner(), JobMode.RUN, msg.text))

    def test_failed_job_matching_last_progress_delivers_failure_on_web_port(self):
        from types import SimpleNamespace as _NS
        from runner import JobMode, JobState

        port, msg = self._web_port("job-err-dup", "重启服务")
        job = _NS(id="job-err", state=JobState.FAILED, summary=None,
                  error="X 不可用", last_event=None, mode=JobMode.RUN)
        self._run_job_with_port(port, msg, job, ["⏳ 收到，处理中...", "X 不可用"])
        events = self._drain(port)
        messages = [e for e in events if e[0] == "message"]
        self.assertEqual(messages, [("message", {"text": "X 不可用", "failure": {"detail": ""}})])
        self.assertEqual(events[-1], messages[0])
        self.assertEqual(self._saved("job-err-dup"),
                         [("user", "重启服务"), ("assistant", "X 不可用")])

    def test_failed_job_matching_last_progress_skips_duplicate_on_telegram_port(self):
        from types import SimpleNamespace as _NS
        from runner import JobMode, JobState

        class TelegramLikePort:
            supports_inline_buttons = False
            supports_attachments = False

            def __init__(self):
                self.edits = []
                self.sent = []

            async def reply(self, _msg, text):
                return "ph-1"

            async def edit_progress(self, _msg, _ph, text):
                self.edits.append(text)
                return True

            async def send_new(self, _msg, text):
                self.sent.append(text)
                return "msg-2"

        port = TelegramLikePort()
        msg = InboundMessage(channel="telegram", operator_id="1", chat_id="tg-err",
                             message_id="1", text="重启服务")
        job = _NS(id="job-err-tg", state=JobState.FAILED, summary=None,
                  error="X 不可用", last_event=None, mode=JobMode.RUN)
        self._run_job_with_port(port, msg, job, ["⏳ 收到，处理中...", "X 不可用"])
        self.assertIn("X 不可用", port.edits)
        self.assertEqual(port.sent, [])

    def test_wrapped_web_port_delivers_and_saves_answer_once(self):
        import asyncio
        from types import SimpleNamespace as _NS
        from unittest.mock import MagicMock

        from channel.types import port_defines
        from conveyor.agents.goal_loop import RecordingPort
        from conveyor.channels.approval_relay import PrefixedOutboundPort
        from runner import JobMode, JobState

        self.assertFalse(port_defines(MagicMock(), "deliver_final"))
        self.assertFalse(port_defines(RecordingPort(MagicMock()), "deliver_final"))

        # RecordingPort around WebChatPort (job turn)
        inner, msg = self._web_port("wrap-record-job", "重启服务")
        wrapped = RecordingPort(inner)
        job = _NS(id="job-rec", state=JobState.COMPLETED, summary="真正的答案",
                  error=None, last_event=None, mode=JobMode.RUN)
        self._run_job_with_port(wrapped, msg, job, ["⏳ 收到，处理中...", "真正的答案"])
        events = self._drain(inner)
        self.assertEqual([e for e in events if e[0] == "message"],
                         [("message", {"text": "真正的答案"})])
        self.assertEqual(wrapped.last_text, "真正的答案")
        self.assertEqual(self._saved("wrap-record-job"),
                         [("user", "重启服务"), ("assistant", "真正的答案")])

        # PrefixedOutboundPort around WebChatPort (job turn)
        prefix = "✅ 已在 Telegram 批准"
        inner_p, msg_p = self._web_port("wrap-prefix-job", "重启服务")
        wrapped_p = PrefixedOutboundPort(inner_p, prefix)
        job_p = _NS(id="job-pref", state=JobState.COMPLETED, summary="真正的答案",
                    error=None, last_event=None, mode=JobMode.RUN)
        self._run_job_with_port(wrapped_p, msg_p, job_p, ["⏳ 收到，处理中...", "真正的答案"])
        events_p = self._drain(inner_p)
        expected = f"{prefix}\n\n真正的答案"
        self.assertEqual([e for e in events_p if e[0] == "message"],
                         [("message", {"text": expected})])
        self.assertEqual(self._saved("wrap-prefix-job"),
                         [("user", "重启服务"), ("assistant", expected)])

        # Both wrappers through ask_chat
        self.settings.chat_tools_enabled = False
        async def fake_stream(_config, _messages):
            yield "聊天答案"

        for chat_id, make_wrapper, want_text in (
            ("wrap-record-chat", RecordingPort, "聊天答案"),
            ("wrap-prefix-chat", lambda p: PrefixedOutboundPort(p, prefix), f"{prefix}\n\n聊天答案"),
        ):
            with self.subTest(chat_id=chat_id):
                base, cmsg = self._web_port(chat_id, "你好")
                wport = make_wrapper(base)
                with patch("runner.chat_client.stream_chat", side_effect=fake_stream):
                    from handlers.chat import ask_chat
                    asyncio.run(ask_chat(cmsg, wport, self.settings, question="你好"))
                cevents = self._drain(base)
                self.assertEqual([e for e in cevents if e[0] == "message"],
                                 [("message", {"text": want_text})])
                self.assertEqual(self._saved(chat_id),
                                 [("user", "你好"), ("assistant", want_text)])
                if isinstance(wport, RecordingPort):
                    self.assertEqual(wport.last_text, "聊天答案")

    def test_wrapped_web_port_delivers_failure_matching_last_progress(self):
        from types import SimpleNamespace as _NS
        from conveyor.agents.goal_loop import RecordingPort
        from conveyor.channels.approval_relay import PrefixedOutboundPort
        from runner import JobMode, JobState

        prefix = "✅ 已在 Telegram 批准"
        for chat_id, make_wrapper, want_text in (
            ("wrap-rec-err", RecordingPort, "X 不可用"),
            ("wrap-pref-err", lambda p: PrefixedOutboundPort(p, prefix), f"{prefix}\n\nX 不可用"),
        ):
            with self.subTest(chat_id=chat_id):
                base, msg = self._web_port(chat_id, "重启服务")
                wport = make_wrapper(base)
                job = _NS(id=f"job-{chat_id}", state=JobState.FAILED, summary=None,
                          error="X 不可用", last_event=None, mode=JobMode.RUN)
                self._run_job_with_port(wport, msg, job, ["⏳ 收到，处理中...", "X 不可用"])
                events = self._drain(base)
                self.assertEqual(
                    [e for e in events if e[0] == "message"],
                    [("message", {"text": want_text, "failure": {"detail": ""}})],
                )
                self.assertEqual(self._saved(chat_id),
                                 [("user", "重启服务"), ("assistant", want_text)])

    def test_agent_job_answer_starting_with_a_progress_emoji_is_saved(self):
        """The job's last progress may look like a status line; its answer still lands."""
        for i, answer in enumerate(("🔧 已修好，重启完成。", "💭 建议先备份。", "⏳ 预计三天完成。")):
            with self.subTest(answer=answer):
                chat_id = f"job-emoji-{i}"
                events = self._run_job_turn(answer, chat_id)
                self.assertEqual(events[-1], ("message", {"text": answer}), events)
                self.assertEqual(self._saved(chat_id),
                                 [("user", "重启服务"), ("assistant", answer)])

    def test_supervisor_chat_answer_starting_with_a_progress_emoji_is_saved(self):
        import asyncio

        from conveyor.web.web_chat_supervisor import _run_supervisor_chat

        binding = {
            "repo_name": "demo", "repo_path": "/tmp/demo", "branch": "main",
            "worktree_path": "/tmp/demo", "managed": True, "head": "abc123",
            "session_id": "web:web-console:supwt-emoji",
        }

        for i, answer in enumerate(("💭 建议先备份。", "⏳ 预计三天。")):
            with self.subTest(answer=answer):
                chat_id = f"supwt-emoji-{i}"
                port, msg = self._web_port(chat_id, "这个方案怎么样")

                async def fake_stream(_config, _messages, _answer=answer):
                    yield f"{_answer}\n[[CONFIDENCE: high]]"

                with patch("conveyor.agents.supervisor_service.resolve_supervisor_chat_session",
                           return_value=binding), \
                        patch("conveyor.agents.supervisor_service.build_supervisor_chat_context",
                              return_value="context"), \
                        patch("runner.chat_client.stream_chat", new=fake_stream):
                    asyncio.run(_run_supervisor_chat(msg, port, self.settings, "这个方案怎么样"))

                events = self._drain(port)
                self.assertEqual([d["text"] for name, d in events if name == "message"], [answer])
                self.assertEqual(self._saved_directly(f"web:web-console:{chat_id}"),
                                 [("user", "这个方案怎么样"), ("assistant", answer)])

    def test_agent_answer_after_turn_timeout_is_saved_and_not_retryable(self):
        """A handed-off job outlives the 180s turn; its answer must still land in history."""
        import asyncio

        async def slow_agent(msg, port, settings, runner, prompt):
            port.on_job_submitted(SimpleNamespace(id="q-slow"))
            await port.reply(msg, "⏳ 收到，处理中...")
            try:
                await asyncio.sleep(0.6)
            except asyncio.CancelledError:
                # What the shielded job delivery does after the waiter is gone.
                async def finish():
                    await asyncio.sleep(0.3)
                    await port.send_new(msg, "后台任务完成：42")
                asyncio.get_running_loop().create_task(finish())
                raise

        with patch("conveyor.web.web_chat.run_web_chat", new=slow_agent), \
                patch("handlers.intent.computer_chat_budget_seconds", return_value=0.2):
            status, events = self.request_sse("/api/chat", {"message": "跑一个很久的任务"})
        self.assertEqual(status, 200)
        names = [name for name, _ in events]
        self.assertNotIn("error", names)
        note = [data["text"] for name, data in events if name == "message"]
        self.assertTrue(note and "后台执行" in note[-1], events)
        session_id = next(data["session_id"] for name, data in events if name == "session")
        import time
        deadline = time.time() + 3
        texts = []
        while time.time() < deadline:
            _, body = self.request("GET", f"/api/chat/history?session_id={session_id}")
            texts = [m["text"] for m in body["messages"]]
            if "后台任务完成：42" in texts:
                break
            time.sleep(0.1)
        self.assertIn("后台任务完成：42", texts)
        self.assertEqual(texts[0], "跑一个很久的任务")

    def test_request_is_in_history_as_soon_as_a_job_exists(self):
        """A dropped phone stream must not lead to resending a request the server already runs."""
        from conveyor.web.web_chat import WebChatPort
        import asyncio, queue as _queue
        sid = "web:web-console:submitted-1"
        port = WebChatPort(_queue.Queue(), self.settings, sid, prompt="跑全部测试")
        port.on_job_submitted(SimpleNamespace(id="q9", channel="web", operator_id="web-console",
                                              chat_id="submitted-1", prompt="跑全部测试"))
        _, body = self.request("GET", f"/api/chat/history?session_id={sid}")
        self.assertEqual([(m["role"], m["text"]) for m in body["messages"]], [("user", "跑全部测试")])
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="submitted-1",
                             message_id=None, text="跑全部测试")
        asyncio.run(port.send_new(msg, "全部通过"))
        _, body = self.request("GET", f"/api/chat/history?session_id={sid}")
        self.assertEqual([(m["role"], m["text"]) for m in body["messages"]],
                         [("user", "跑全部测试"), ("assistant", "全部通过")])

    def test_approve_refuses_when_the_shown_argument_changed(self):
        from handlers.tools.confirm import create_pending, get_pending
        action = create_pending("notes.add", "the real note", "web-console", "web-x", "web")
        status, body = self.request("POST", f"/api/approvals/{action.token}/approve",
                                    {"expected_arg": "what the card showed earlier"})
        self.assertEqual(status, 409, body)
        self.assertIsNotNone(get_pending(action.token))  # still pending, nothing ran

    def test_queued_notice_does_not_swallow_the_later_answer(self):
        from conveyor.web.web_chat import WebChatPort
        import asyncio, queue as _queue
        port = WebChatPort(_queue.Queue(), self.settings, "web:web-console:queued-1", prompt="排队的问题")
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="queued-1",
                             message_id=None, text="排队的问题")
        asyncio.run(port.note_queued(msg, "已排队，前面还有 1 个任务"))
        asyncio.run(port.send_new(msg, "真正的答案"))
        _, body = self.request("GET", "/api/chat/history?session_id=web:web-console:queued-1")
        texts = [(m["role"], m["text"]) for m in body["messages"]]
        self.assertEqual(texts[0], ("user", "排队的问题"))
        self.assertIn(("assistant", "真正的答案"), texts)
        self.assertEqual(sum(1 for role, _ in texts if role == "user"), 1)

    def test_task_suggestion_roundtrip_and_explicit_execution(self):
        for outcome in ("escalate", "unavailable"):
            with self.subTest(outcome=outcome):
                prompt = f"修复项目测试并说明结果 ({outcome})"
                with patch("handlers.chat.ask_chat", new=AsyncMock(return_value=(outcome, None))), \
                        patch("conveyor.entrypoints.web_console.submit_codex_job", new=AsyncMock()) as submit:
                    status, events = self.request_sse("/api/chat", {"message": prompt})
                    submit.assert_not_called()
                self.assertEqual(status, 200)
                session_id = next(data["session_id"] for name, data in events if name == "session")
                suggestion = next(data["task_suggestion"] for name, data in events if name == "message")
                self.assertEqual(suggestion, {"prompt": prompt, "session_id": session_id})

                status, body = self.request("GET", f"/api/chat/history?session_id={session_id}")
                self.assertEqual(status, 200)
                self.assertEqual(body["messages"][-1]["task_suggestion"], suggestion)
                self.assertEqual(body["messages"][-1]["kind"], "task_suggestion")

                submit = AsyncMock(return_value=(True, "queued", SimpleNamespace(id="handoff-job")))
                with patch("conveyor.entrypoints.web_console.submit_codex_job", new=submit), \
                        patch("conveyor.entrypoints.web_console.WebConsoleHandler._handle_task", new=AsyncMock()) as dispatch:
                    status, body = self.request("POST", "/api/tasks", {
                        "prompt": suggestion["prompt"], "session_id": suggestion["session_id"],
                        "mode": "run", "execution_only": True,
                    })
                self.assertEqual(status, 202)
                self.assertEqual(body["job_id"], "handoff-job")
                self.assertEqual(body["session_id"], session_id)
                dispatch.assert_not_called()
                submit.assert_awaited_once()
                msg = submit.await_args.args[0]
                self.assertEqual(msg.channel, "web")
                self.assertEqual(msg.chat_id, session_id.split(":", 2)[2])
                self.assertEqual(submit.await_args.kwargs["prompt"], prompt)
                self.assertFalse(submit.await_args.kwargs["wait"])

    def test_read_tool_roundtrip(self):
        self.settings.chat_tools_enabled = True

        responses = [
            {
                "role": "assistant",
                "tool_calls": [{
                    "id": "tc-1",
                    "type": "function",
                    "function": {
                        "name": "service_status",
                        "arguments": json.dumps({"arg": "conveyor"}),
                    },
                }],
            },
            {
                "role": "assistant",
                "content": "Conveyor service is running smoothly.",
            },
        ]

        async def fake_complete_chat(_config, _messages, tools=None):
            return responses.pop(0)

        async def fake_run_tool(_settings, tool_name, arg, **_kwargs):
            return "Active: active (running)"

        with (
            patch("handlers.chat_tools.complete_chat", side_effect=fake_complete_chat),
            patch("handlers.chat_tools.run_tool", side_effect=fake_run_tool),
        ):
            status, events = self.request_sse("/api/chat", {"message": "How is conveyor?"})

        self.assertEqual(status, 200)
        event_names = [e[0] for e in events]
        self.assertEqual(event_names[0], "session")
        self.assertEqual(event_names[-1], "done")
        self.assertEqual(events[-1][1]["outcome"], "answered")

        messages = [e[1] for e in events if e[0] == "message"]
        self.assertTrue(len(messages) >= 1)
        self.assertEqual(messages[0]["text"], "Conveyor service is running smoothly.")
        statuses = [data["text"] for name, data in events if name == "status"]
        self.assertTrue(any("正在读取" in text for text in statuses))
        self.assertTrue(any("正在整理回答" in text for text in statuses))
        self.assertLess(event_names.index("status"), event_names.index("message"))

    def test_write_tool_approval_lifecycle(self):
        self.settings.chat_tools_enabled = True

        tool_resp = {
            "role": "assistant",
            "tool_calls": [{
                "id": "tc-write",
                "type": "function",
                "function": {
                    "name": "service_restart",
                    "arguments": json.dumps({"arg": "conveyor"}),
                },
            }],
        }

        async def fake_complete_chat(_config, _messages, tools=None):
            return tool_resp

        with patch("handlers.chat_tools.complete_chat", side_effect=fake_complete_chat):
            status, events = self.request_sse("/api/chat", {"message": "Restart conveyor"})

        self.assertEqual(status, 200)
        approval_events = [e[1] for e in events if e[0] == "approval"]
        self.assertEqual(len(approval_events), 1)
        token = approval_events[0]["id"]
        self.assertEqual(approval_events[0]["tool_name"], "service_restart")
        self.assertEqual(approval_events[0]["arg"], "conveyor")

        # GET /api/approvals lists it with kind tool
        status, apprs_body = self.request("GET", "/api/approvals")
        self.assertEqual(status, 200)
        tool_apprs = [a for a in apprs_body["approvals"] if a.get("id") == token]
        self.assertEqual(len(tool_apprs), 1)
        self.assertEqual(tool_apprs[0]["kind"], "tool")
        self.assertEqual(tool_apprs[0]["tool_name"], "service_restart")
        self.assertEqual(tool_apprs[0]["status"], "pending")

        # Approve executes the tool exactly once
        execute_mock = AsyncMock(return_value="Restarted conveyor unit.")
        with patch("handlers.tools.runner.run_tool", side_effect=execute_mock):
            status, result = self.request("POST", f"/api/approvals/{token}/approve")

        self.assertEqual(status, 200)
        self.assertEqual(result["kind"], "tool")
        self.assertEqual(result["status"], "accepted")
        self.assertIn("Restarted conveyor unit.", result["result"])
        execute_mock.assert_called_once()

        # Second approve returns 404 / expired
        status, _ = self.request("POST", f"/api/approvals/{token}/approve")
        self.assertEqual(status, 404)

        # Reject path
        token2_action = create_pending("service_restart", "conveyor", "web-console", "web-ch2", "web")
        token2 = token2_action.token

        run_mock = AsyncMock()
        with patch("handlers.tools.runner.run_tool", side_effect=run_mock):
            status, reject_result = self.request("POST", f"/api/approvals/{token2}/reject")

        self.assertEqual(status, 200)
        self.assertEqual(reject_result["kind"], "tool")
        self.assertEqual(reject_result["status"], "rejected")
        self.assertIn("已取消", reject_result["result"])
        # Executor must NOT run on reject
        run_mock.assert_not_called()

    def test_conversation_picker_http_auth_creation_and_web_identity(self):
        import os
        from conveyor.core.config import Settings
        from conveyor.agents.agents import AgentStore
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            settings=Settings(telegram_bot_token='test',telegram_allowed_user_id=1,
                codex_workspace_root=root,codex_bin='codex',codex_task_root=root/'tasks',
                codex_model=None,codex_timeout_seconds=30,codex_retry_429_delays_seconds=(),
                telegram_progress_seconds=1,codex_memory_root=root,user_timezone='UTC',
                agents_enabled=True,chat_mode='auto',chat_api_key='test',chat_model='test')
            flags={'CONVEYOR_NAMED_AGENTS':'1','CONVEYOR_AGENT_CONTEXT':'1','CONVEYOR_AGENT_CHANNEL_ROUTING':'1'}
            with patch.dict(os.environ,flags), patch.object(self.control,'settings',settings):
                agent=AgentStore(settings).create({'name':'Topic Agent','tools_allowlist':[]})
                path='/api/agent-conversations?agent_id='+agent['id']
                self.assertEqual(self.request('GET',path,authorized=False)[0],401)
                status,body=self.request('GET',path)
                self.assertEqual(status,200)
                self.assertEqual(len(body['conversations']),1)
                root=body['conversations'][0]
                self.assertRegex(root['created_at'],r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$')
                # Nothing said yet: the last activity is the creation.
                self.assertEqual(root['last_activity'],root['created_at'])
                self.assertEqual(self.request('POST','/api/agent-conversations/new',
                    {'agent_id':agent['id'],'title':'new'})[0],403)

                def create(origin):
                    conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=5)
                    headers={'Authorization':'Bearer '+TOKEN,'Content-Type':'application/json',
                             'X-Requested-With':'XMLHttpRequest','Origin':origin}
                    conn.request('POST','/api/agent-conversations/new',
                        body=json.dumps({'agent_id':agent['id'],'title':'Budget topic'}),headers=headers)
                    response=conn.getresponse(); payload=json.loads(response.read()); conn.close()
                    return response.status,payload

                self.assertEqual(create('https://outside.invalid')[0],403)
                status,body=create('http://127.0.0.1:'+str(self.port))
                self.assertEqual(status,201)
                sid=body['conversation']['session_id']
                self.assertTrue(sid.startswith('web:web-console:topic-'))
                created=body['conversation']
                self.assertEqual(created['last_activity'],created['created_at'])
                from conveyor.agents.agent_context import resolve
                ctx=resolve(settings,'web',sid.split(':',2)[2],'web-console')
                self.assertEqual(ctx.agent_id,agent['id'])
                self.assertEqual(ctx.origin_channel,'web')
                self.assertEqual(ctx.tool_capabilities,frozenset())
                self.assertEqual(self.request('POST','/api/chat',{'message':'hello',
                    'session_id':'web:web-console:topic-'+('f'*32)})[0],400)
                async def stream(config,messages):
                    yield 'Topic response\n[[confidence:high]]'
                with patch('runner.chat_client.stream_chat',new=stream):
                    status,events=self.request_sse('/api/chat',{'message':'hello','session_id':sid})
                self.assertEqual(status,200)
                self.assertTrue(any(kind=='done' for kind,_ in events))
                _,history=self.request('GET','/api/chat/history?session_id='+sid)
                self.assertIn('Topic response',str(history['messages']))
                # After a reply the topic's last activity is its newest message.
                from datetime import datetime
                from conveyor.core.transcript_store import get_transcript_store
                _,listing=self.request('GET',path)
                topic=next(row for row in listing['conversations'] if row['session_id']==sid)
                self.assertEqual(topic['created_at'],created['created_at'])
                self.assertEqual(topic['last_activity'],get_transcript_store(settings).last_message(sid)['created_at'])
                when=lambda value: datetime.fromisoformat(value.replace('Z','+00:00'))
                self.assertGreater(when(topic['last_activity']),when(topic['created_at']))
                AgentStore(settings).archive(agent['id'])
                self.assertEqual(self.request('GET',path)[0],404)

    def test_conversation_index_orders_recent_activity_and_history_cards(self):
        import os
        from conveyor.core.config import Settings
        from conveyor.agents.agents import AgentStore
        from conveyor.core.transcript_store import get_transcript_store
        from conveyor.web.web_agent_conversations_api import conversation_status
        from conveyor.web.web_chat import build_history
        self.assertEqual(conversation_status({'latest_job': {'state': 'running'}}, set(), 's'), 'working')
        self.assertEqual(conversation_status({'latest_job': {'state': 'queued'}}, set(), 's'), 'working')
        self.assertEqual(conversation_status({}, {'s'}, 's'), 'waiting')
        self.assertEqual(conversation_status({}, set(), 's'), 'idle')
        synthetic = build_history({'id': 's', 'messages': [], 'jobs': [{
            'id': 'job-synth', 'state': 'completed', 'updated_at': '2026-01-02T00:00:00Z',
            'changed_files': [{'path': 'a.py'}, {'path': 'b.py'}],
            'metadata': {'additions': 4, 'deletions': 1},
        }]})
        self.assertEqual(synthetic[0]['kind'], 'change_card')
        self.assertEqual(synthetic[0]['change_card']['files'], 2)
        self.assertEqual(synthetic[0]['change_card']['additions'], 4)
        self.assertEqual(synthetic[0]['change_card']['job_id'], 'job-synth')
        again = build_history({'id': 's', 'messages': [{
            'role': 'assistant', 'content': '', 'kind': 'change_card', 'created_at': 't',
            'metadata': {'job_id': 'job-synth', 'files': 2, 'additions': 4, 'deletions': 1},
        }], 'jobs': [{
            'id': 'job-synth', 'state': 'completed', 'changed_files': [{'path': 'a.py'}],
        }]})
        self.assertEqual(sum(1 for item in again if item.get('kind') == 'change_card'), 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(telegram_bot_token='test', telegram_allowed_user_id=1,
                codex_workspace_root=root, codex_bin='codex', codex_task_root=root / 'tasks',
                codex_model=None, codex_timeout_seconds=30, codex_retry_429_delays_seconds=(),
                telegram_progress_seconds=1, codex_memory_root=root, user_timezone='UTC',
                agents_enabled=True, chat_mode='auto', chat_api_key='test', chat_model='test')
            flags = {'CONVEYOR_NAMED_AGENTS': '1', 'CONVEYOR_AGENT_CONTEXT': '1', 'CONVEYOR_AGENT_CHANNEL_ROUTING': '1'}
            with patch.dict(os.environ, flags), patch.object(self.control, 'settings', settings):
                self.assertEqual(self.request('GET', '/api/conversations', authorized=False)[0], 401)
                older = AgentStore(settings).create({'name': 'Older', 'tools_allowlist': []})
                newer = AgentStore(settings).create({'name': 'Newer', 'tools_allowlist': []})
                status, body = self.request('GET', '/api/conversations')
                self.assertEqual(status, 200)
                rows = body['conversations']
                self.assertGreaterEqual(len(rows), 2)
                by_agent = {row['agent_id']: row for row in rows}
                self.assertIn(older['id'], by_agent)
                self.assertIn(newer['id'], by_agent)
                sample = by_agent[newer['id']]
                for key in ('session_id', 'preview', 'status', 'last_failed', 'agent_name', 'agent_color', 'origin_channel', 'last_activity', 'workspace_path', 'is_root'):
                    self.assertIn(key, sample)
                self.assertEqual(sample['agent_name'], 'Newer')
                self.assertTrue(sample['is_root'])
                self.assertEqual(sample['status'], 'idle')
                self.assertFalse(sample['last_failed'])
                store = get_transcript_store(settings)
                sid = sample['session_id']
                store.append(sid, 'assistant', '账单对过了', kind='chat')
                store.append(sid, 'assistant', '', kind='change_card', metadata={
                    'job_id': 'job-live', 'files': 3, 'additions': 12, 'deletions': 4, 'state': 'completed',
                })
                store.append(sid, 'assistant', '', kind='delegation_card', metadata={
                    'from_agent': newer['id'], 'to_agent': older['id'],
                    'from_name': 'Newer', 'to_name': 'Older', 'status': 'leased', 'result': '对比写好了',
                })
                store.append(sid, 'assistant', 'provider exploded', kind='error')
                _, listing = self.request('GET', '/api/conversations')
                ordered = listing['conversations']
                self.assertEqual(ordered[0]['session_id'], sid)
                self.assertTrue(ordered[0]['last_failed'])
                self.assertNotIn('provider exploded', ordered[0]['preview'])
                self.assertIn('账单对过了', ordered[0]['preview'])
                _, history = self.request('GET', '/api/chat/history?session_id=' + sid)
                cards = {item.get('kind'): item for item in history['messages']}
                self.assertEqual(cards['change_card']['change_card']['files'], 3)
                self.assertEqual(cards['change_card']['change_card']['additions'], 12)
                self.assertEqual(cards['change_card']['change_card']['deletions'], 4)
                self.assertEqual(cards['delegation_card']['delegation_card']['from_name'], 'Newer')
                self.assertEqual(cards['delegation_card']['delegation_card']['to_name'], 'Older')
                self.assertEqual(cards['delegation_card']['delegation_card']['status'], 'leased')
                self.assertEqual(cards['delegation_card']['delegation_card']['result'], '对比写好了')

    def test_conversation_archive_http_csrf_cap_and_round_trip(self):
        import os
        from conveyor.core.config import Settings
        from conveyor.agents.agents import AgentStore
        from conveyor.core.transcript_store import get_transcript_store
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                telegram_bot_token='test', telegram_allowed_user_id=1,
                codex_workspace_root=root, codex_bin='codex', codex_task_root=root / 'tasks',
                codex_model=None, codex_timeout_seconds=30, codex_retry_429_delays_seconds=(),
                telegram_progress_seconds=1, codex_memory_root=root, user_timezone='UTC',
                agents_enabled=True, chat_mode='auto', chat_api_key='test', chat_model='test')
            flags = {'CONVEYOR_NAMED_AGENTS': '1', 'CONVEYOR_AGENT_CONTEXT': '1', 'CONVEYOR_AGENT_CHANNEL_ROUTING': '1'}
            with patch.dict(os.environ, flags), patch.object(self.control, 'settings', settings):
                agent = AgentStore(settings).create({'name': 'Archivist', 'tools_allowlist': []})
                origin = 'http://127.0.0.1:' + str(self.port)

                def post(path, payload, *, origin_value=origin, requested=True):
                    conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
                    headers = {'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json'}
                    if requested:
                        headers['X-Requested-With'] = 'XMLHttpRequest'
                    if origin_value:
                        headers['Origin'] = origin_value
                    conn.request('POST', path, body=json.dumps(payload), headers=headers)
                    response = conn.getresponse()
                    raw = response.read()
                    conn.close()
                    return response.status, json.loads(raw or b'{}')

                for path in ('/api/agent-conversations/archive', '/api/agent-conversations/unarchive'):
                    self.assertEqual(self.request('POST', path, {'items': []}, authorized=False)[0], 401)
                    self.assertEqual(self.request('POST', path, {'items': []})[0], 403)
                    self.assertEqual(post(path, {'items': []}, origin_value='https://outside.invalid')[0], 403)
                    self.assertEqual(post(path, {'items': [{'agent_id': agent['id'], 'id': 'x'} for _ in range(201)]})[0], 400)

                status, body = post('/api/agent-conversations/archive', {'items': [{'agent_id': 'missing-agent', 'id': 'gone'}]})
                self.assertEqual(status, 200)
                self.assertEqual(body, {'archived': [], 'skipped': [{'id': 'gone', 'reason': 'not_found'}]})

                _, listing = self.request('GET', '/api/conversations')
                root_row = next(row for row in listing['conversations'] if row['agent_id'] == agent['id'] and row['is_root'])
                status, body = post('/api/agent-conversations/archive', {'items': [{'agent_id': agent['id'], 'id': root_row['id']}]})
                self.assertEqual(status, 200)
                self.assertEqual(body['archived'], [])
                self.assertEqual(body['skipped'], [{'id': root_row['id'], 'reason': 'root'}])
                _, still = self.request('GET', '/api/conversations')
                self.assertIn(root_row['id'], [row['id'] for row in still['conversations']])

                status, created = post('/api/agent-conversations/new', {'agent_id': agent['id'], 'title': 'Budget topic'})
                self.assertEqual(status, 201)
                conv = created['conversation']
                get_transcript_store(settings).append(conv['session_id'], 'assistant', '账单对过了', kind='chat')
                status, body = post('/api/agent-conversations/archive', {'items': [
                    {'agent_id': 'missing-agent', 'id': 'gone'},
                    {'agent_id': agent['id'], 'id': conv['id']},
                ]})
                self.assertEqual(status, 200)
                self.assertEqual(body['archived'], [conv['id']])
                self.assertEqual(body['skipped'], [{'id': 'gone', 'reason': 'not_found'}])
                _, hidden = self.request('GET', '/api/conversations')
                self.assertNotIn(conv['id'], [row['id'] for row in hidden['conversations']])
                _, history = self.request('GET', '/api/chat/history?session_id=' + conv['session_id'])
                self.assertIn('账单对过了', str(history['messages']))

                status, body = post('/api/agent-conversations/unarchive', {'items': [{'agent_id': agent['id'], 'id': conv['id']}]})
                self.assertEqual(status, 200)
                self.assertEqual(body['unarchived'], [conv['id']])
                _, shown = self.request('GET', '/api/conversations')
                self.assertIn(conv['id'], [row['id'] for row in shown['conversations']])

    def test_change_cards_sit_at_their_time_and_carry_the_apply_result(self):
        import sqlite3
        from conveyor.web.web_chat import build_history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state").mkdir()
            db = sqlite3.connect(str(root / "state" / "job_queue.sqlite3"))
            db.execute("""CREATE TABLE web_approvals (id TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                action TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
                expires_at REAL NOT NULL, decided_at TEXT, result TEXT)""")
            now = time.time()
            db.executemany("INSERT INTO web_approvals VALUES (?,?,?,?,?,?,?,?)", [
                ("a1", "job-applied", "apply", "rejected", "2026-01-01T00:00:01+00:00", now - 10, "x", None),
                ("a2", "job-applied", "apply", "accepted", "2026-01-01T00:00:02+00:00", now - 10, "x", "Applied 2 files"),
                ("a3", "job-waiting", "discard", "pending", "2026-01-01T00:00:03+00:00", now + 300, None, None),
                ("a4", "job-expired", "apply", "pending", "2026-01-01T00:00:04+00:00", now - 1, None, None),
            ])
            db.commit()
            db.close()
            settings = SimpleNamespace(codex_memory_root=root)
            session = {"id": "s", "messages": [
                {"role": "user", "content": "改登录页", "kind": "chat", "created_at": "2026-01-01T00:00:00+00:00"},
                {"role": "assistant", "content": "改好了", "kind": "chat", "created_at": "2026-01-01T00:00:10+00:00"},
                {"role": "user", "content": "再看看别的", "kind": "chat", "created_at": "2026-01-01T00:01:00+00:00"},
            ], "jobs": [
                {"id": "job-applied", "state": "completed", "changed_files": [],
                 "finished_at": "2026-01-01T00:00:05+00:00"},
                {"id": "job-waiting", "state": "completed", "changed_files": [{"path": "a.py"}],
                 "finished_at": "2026-01-01T00:00:30+00:00"},
                {"id": "job-expired", "state": "completed", "changed_files": [{"path": "b.py"}],
                 "finished_at": "2026-01-01T00:02:00+00:00"},
                {"id": "job-clean", "state": "completed", "changed_files": []},
            ]}
            history = build_history(session, settings=settings)
            self.assertEqual(
                [item.get("change_card", {}).get("job_id") or item["text"] for item in history],
                ["改登录页", "job-applied", "改好了", "job-waiting", "再看看别的", "job-expired"])
            cards = {item["change_card"]["job_id"]: item["change_card"] for item in history
                     if item["kind"] == "change_card"}
            self.assertEqual(cards["job-applied"]["decision"], "applied")
            self.assertEqual(cards["job-applied"]["outcome"], "已经应用到项目里。")
            self.assertEqual(cards["job-applied"]["detail"], "Applied 2 files")
            self.assertEqual(cards["job-waiting"]["decision"], "pending")
            self.assertIn("待处理", cards["job-waiting"]["outcome"])
            self.assertEqual(cards["job-expired"]["decision"], "")
            self.assertEqual(cards["job-expired"]["outcome"], "")

    def test_history_unknown_session_is_empty_200(self):
        status, body = self.request("GET", "/api/chat/history?session_id=web%3Aweb-console%3Awebchat-doesnotexist")
        self.assertEqual(status, 200)
        self.assertEqual(body["messages"], [])

    def test_unpersisted_durable_session_id_is_accepted(self):
        self.settings.chat_tools_enabled = False

        async def fake_stream_chat(_config, _messages):
            yield "ok"

        sid = "web:web-console:webchat-abc123def456"
        with patch("runner.chat_client.stream_chat", side_effect=fake_stream_chat):
            status, events = self.request_sse("/api/chat", {"message": "hi", "session_id": sid})
        self.assertEqual(status, 200)
        self.assertEqual(events[0][1]["session_id"], sid)

    def test_history_resolves_approval_prompts(self):
        self.settings.chat_tools_enabled = True
        tool_resp = {
            "role": "assistant",
            "tool_calls": [{"id": "tc-h", "type": "function", "function": {
                "name": "service_restart", "arguments": json.dumps({"arg": "conveyor"}),
            }}],
        }

        async def fake_complete_chat(_config, _messages, tools=None):
            return tool_resp

        def ask(sid=None):
            body = {"message": "Restart conveyor"}
            if sid:
                body["session_id"] = sid
            with patch("handlers.chat_tools.complete_chat", side_effect=fake_complete_chat):
                _, events = self.request_sse("/api/chat", body)
            names = [e[0] for e in events]
            self.assertNotIn("message", names)  # redundant "已请求确认" note suppressed
            return events[0][1]["session_id"], next(e[1]["id"] for e in events if e[0] == "approval")

        sid, t1 = ask()
        _, t2 = ask(sid)
        _, t3 = ask(sid)

        def approvals():
            _, body = self.request("GET", f"/api/chat/history?session_id={sid}")
            return [m["approval"] for m in body["messages"] if m.get("approval")]

        self.assertEqual([a["status"] for a in approvals()], ["pending", "pending", "pending"])
        with patch("handlers.tools.runner.run_tool", AsyncMock(return_value="Restarted.")):
            self.assertEqual(self.request("POST", f"/api/approvals/{t1}/approve")[0], 200)
        self.assertEqual(self.request("POST", f"/api/approvals/{t2}/reject")[0], 200)
        from handlers.tools.confirm import pop_pending
        pop_pending(t3)  # simulate TTL expiry / restart
        result = approvals()
        self.assertEqual([a["status"] for a in result], ["approved", "denied", "expired"])
        self.assertEqual({a["tool_name"] for a in result}, {"service_restart"})

    def test_history_legacy_prompt_without_metadata_is_closed(self):
        from conveyor.web.web_chat import build_history
        session = {"messages": [
            {"role": "user", "content": "add note", "kind": "chat", "metadata": {}},
            {"role": "assistant", "content": "⚠️ 危险操作需确认\n\n工具: notes.add\n\n确认执行？", "kind": "chat", "metadata": {}},
        ]}
        out = build_history(session)
        self.assertNotIn("approval", out[0])
        self.assertEqual(out[1]["approval"]["status"], "closed")
        self.assertEqual(build_history(None), [])

    def test_history_busy_lane_answer_keeps_the_approval_open(self):
        from conveyor.web.web_chat import build_history
        from handlers.tools.confirm import clear_all_pending, create_pending, pop_pending
        from handlers.tools.executors import PI_LANE_BUSY_TEXT
        clear_all_pending()
        self.addCleanup(clear_all_pending)
        action = create_pending("pi.destructive_task", "删除 /tmp/x", "web-console", "chat-busy", "web")
        token = action.token
        prompt = {"role": "assistant", "content": "⚠️ 危险操作需确认", "kind": "tool_approval", "created_at": "",
                  "metadata": {"approval_id": token, "tool_name": "pi.destructive_task", "arg": "删除 /tmp/x"}}
        busy = {"role": "assistant", "content": PI_LANE_BUSY_TEXT, "kind": "tool_result", "created_at": "",
                "metadata": {"approval_id": token, "tool_name": "pi.destructive_task", "decision": "not_run"}}

        def approval(messages):
            return next(m["approval"] for m in build_history({"messages": messages}) if m.get("approval"))

        live = approval([prompt, busy])
        self.assertEqual(live["status"], "pending")
        self.assertGreater(live["expires_in_seconds"], 0)
        pop_pending(token)
        self.assertEqual(approval([prompt, busy])["status"], "expired")
        approved = {"role": "assistant", "content": "已删除", "kind": "tool_result", "created_at": "",
                    "metadata": {"approval_id": token, "tool_name": "pi.destructive_task", "decision": "approved"}}
        self.assertEqual(approval([prompt, busy, approved])["status"], "approved")

    def test_plain_console_takeover_status_unavailable(self):
        status, body = self.request("GET", "/api/takeover/status")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"available": False, "enabled": False})
        status, _ = self.request("GET", "/api/takeover/status", authorized=False)
        self.assertEqual(status, 401)

    def test_telegram_token_rejected_from_web(self):
        tg_action = create_pending("service_restart", "nginx", "user1", "tg1", "telegram")
        token = tg_action.token

        status, _ = self.request("POST", f"/api/approvals/{token}/approve")
        self.assertEqual(status, 404)

        status, _ = self.request("POST", f"/api/approvals/{token}/reject")
        self.assertEqual(status, 404)

    def test_existing_job_approvals_have_kind_job(self):
        # Insert a job approval directly into web_approvals
        conn = self.control._connect()
        try:
            with conn:
                conn.execute(
                    """INSERT INTO web_approvals (id, job_id, action, status, created_at, expires_at)
                       VALUES ('job-appr-1', 'job-123', 'apply', 'pending', '2026-01-01T00:00:00Z', ?)""",
                    (time.time() + 300,),
                )
        finally:
            conn.close()

        status, body = self.request("GET", "/api/approvals")
        self.assertEqual(status, 200)
        job_apprs = [a for a in body["approvals"] if a.get("id") == "job-appr-1"]
        self.assertEqual(len(job_apprs), 1)
        self.assertEqual(job_apprs[0]["kind"], "job")
        self.assertEqual(job_apprs[0]["job_id"], "job-123")
        self.assertEqual(job_apprs[0]["action"], "apply")

    def _saved_rows(self, session_id: str) -> list[tuple[str, str, str]]:
        from conveyor.core.transcript_store import get_transcript_store

        return [
            (m["role"], m.get("kind", ""), m["content"])
            for m in get_transcript_store(self.settings).messages(session_id)
        ]

    def _events_for_chat(self, chat_id: str) -> list[tuple[str, dict]]:
        import sqlite3

        db_path = self.settings.codex_memory_root / "state" / "job_queue.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT kind, payload_json FROM agent_events WHERE session_id = ? ORDER BY sequence",
                (chat_id,),
            ).fetchall()
        finally:
            conn.close()
        return [(kind, json.loads(payload)) for kind, payload in rows]

    def test_chat_error_is_saved_once_in_web_chat_history(self):
        from conveyor.web import web_chat
        from runner.chat_client import ChatError

        chat_id = "chat-error-once"
        port, msg = self._web_port(chat_id, "怎么换灯泡")

        async def failing_stream(_config, _messages):
            raise ChatError("Cannot connect to host bad.invalid")
            yield  # pragma: no cover

        old_tools = self.settings.chat_tools_enabled
        self.settings.chat_tools_enabled = False
        try:
            with patch("runner.chat_client.stream_chat", new=failing_stream), \
                    patch("conveyor.agents.main_router.maybe_route", new=AsyncMock(return_value=False)), \
                    patch("handlers.intent.computer_chat_route", return_value=None), \
                    patch("handlers.chat.routes_to_agent", return_value=False), \
                    patch("handlers.chat.readonly_host_tool", return_value=None), \
                    patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                    patch("conveyor.automation.overnight_chat.route", return_value=None), \
                    patch("handlers.intent.project_progress_route", return_value=None), \
                    patch("conveyor.agents.goal_loop.parse_goal_command", return_value=None), \
                    patch("conveyor.agents.chat_intents.maybe_handle_web_chat", new=AsyncMock(return_value=False)):
                asyncio.run(web_chat.run_web_chat(msg, port, self.settings, None, "怎么换灯泡"))
        finally:
            self.settings.chat_tools_enabled = old_tools

        rows = self._saved_rows(port.durable_session_id)
        self.assertEqual([r[:2] for r in rows], [("user", "chat"), ("assistant", "error")])
        self.assertEqual(rows[0][2], "怎么换灯泡")
        self.assertIn("连不上模型服务", rows[1][2])
        msg_events = [e for e in self._drain(port) if e[0] == "message"]
        self.assertEqual(len(msg_events), 1)
        self.assertEqual(msg_events[0][1]["text"], rows[1][2])

    def test_web_chat_port_dedupes_same_final_and_keeps_distinct_finals(self):
        port, msg = self._web_port("web-chat-distinct-finals", "q")
        asyncio.run(port.deliver_final(msg, port.placeholder_id, "第一条"))
        asyncio.run(port.deliver_final(msg, port.placeholder_id, "第一条"))
        asyncio.run(port.deliver_final(msg, port.placeholder_id, "第二条"))
        self.assertEqual(
            self._saved_rows(port.durable_session_id),
            [("user", "chat", "q"), ("assistant", "chat", "第一条"), ("assistant", "chat", "第二条")],
        )

    def test_console_outbound_tool_progress_is_status_only_and_keeps_answer(self):
        from conveyor.web.console.outbound import WebOutbound

        chat_id = "console-tool-progress"
        sid = f"web:web-console:{chat_id}"
        port = WebOutbound(self.settings, sid, is_codex=False, prompt="q")
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id=chat_id, message_id=None, text="q")

        port.persist_request(msg)
        asyncio.run(port.reply(msg, "💭 …"))
        asyncio.run(port.edit_progress(msg, "web-placeholder", "🧩 正在读取：系统状态…"))
        asyncio.run(port.deliver_final(msg, "web-placeholder", "真正的答案"))

        self.assertEqual(
            self._saved_rows(sid),
            [("user", "chat", "q"), ("assistant", "chat", "真正的答案")],
        )
        events = self._events_for_chat(chat_id)
        completed = [payload["text"] for kind, payload in events if kind == "assistant.completed"]
        deltas = [payload["text"] for kind, payload in events if kind == "assistant.delta"]
        self.assertEqual(completed, ["真正的答案"])
        self.assertEqual(deltas, ["🧩 正在读取：系统状态…"])

    def test_console_outbound_dedupes_same_final_and_keeps_distinct_finals(self):
        from conveyor.web.console.outbound import WebOutbound

        chat_id = "console-distinct-finals"
        sid = f"web:web-console:{chat_id}"
        port = WebOutbound(self.settings, sid, is_codex=False, prompt="q")
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id=chat_id, message_id=None, text="q")

        asyncio.run(port.deliver_final(msg, "web-placeholder", "第一条"))
        asyncio.run(port.deliver_final(msg, "web-placeholder", "第一条"))
        asyncio.run(port.deliver_final(msg, "web-placeholder", "第二条"))

        self.assertEqual(
            self._saved_rows(sid),
            [("user", "chat", "q"), ("assistant", "chat", "第一条"), ("assistant", "chat", "第二条")],
        )

    def test_console_run_and_fix_jobs_store_single_codex_row(self):
        from conveyor.web.console.outbound import WebOutbound
        from handlers.jobs import _execute_codex_job, submit_codex_job
        from runner import JobMode, JobState

        settings = SimpleNamespace(
            codex_memory_root=self.settings.codex_memory_root,
            conveyor_progress_mode="compact",
            conveyor_session_enabled=False,
            conveyor_max_jobs_per_hour=100,
            conveyor_max_pending_jobs=10,
            chat_history_turns=5,
            agent_parallel_jobs=1,
        )

        cases = [
            ("run-no-tool", JobMode.RUN, False, False),
            ("run-with-tool", JobMode.RUN, True, False),
            ("fix-with-tool", JobMode.FIX, True, False),
            ("run-direct-exec", JobMode.RUN, True, True),
        ]
        for chat_id, mode, with_tool, direct in cases:
            with self.subTest(case=chat_id):
                sid = f"web:web-console:{chat_id}"
                port = WebOutbound(settings, sid, is_codex=(mode == JobMode.FIX), prompt="执行任务")
                msg = InboundMessage(
                    channel="web", operator_id="web-console", chat_id=chat_id, message_id=None, text="执行任务",
                )
                port.persist_request(msg)
                job = SimpleNamespace(
                    id=f"job-{chat_id}", state=JobState.COMPLETED, summary="任务完成：答案",
                    error=None, last_event=None, mode=mode,
                )

                class StubRunner:
                    name = "codex"

                    def __init__(self):
                        self.settings = settings
                        self.current_job = None

                    async def start(self, _mode, _prompt, on_progress, **_options):
                        if with_tool:
                            await on_progress("🔧 bash: ls")
                        return job

                queue = JobQueue(max_length=10)
                queue.configure(settings, runner=None, recover=False)
                with patch("handlers.job_queue.get_job_queue", return_value=queue):
                    if direct:
                        asyncio.run(_execute_codex_job(
                            msg, port, StubRunner(), mode, "执行任务", queue_job_id=f"qj-{chat_id}",
                        ))
                    else:
                        asyncio.run(submit_codex_job(
                            msg, port, StubRunner(), mode=mode, prompt="执行任务", wait=True,
                        ))

                self.assertEqual(
                    self._saved_rows(sid),
                    [("user", "chat", "执行任务"), ("assistant", "codex", "任务完成：答案")],
                )
                completed = [
                    payload["text"]
                    for kind, payload in self._events_for_chat(chat_id)
                    if kind == "assistant.completed"
                ]
                self.assertEqual(completed, ["任务完成：答案"])

    def test_console_job_early_errors_still_save_single_row(self):
        from conveyor.agents import agent_context
        from conveyor.web.console.outbound import WebOutbound
        from handlers.jobs import submit_codex_job
        from runner import JobMode

        settings = SimpleNamespace(
            codex_memory_root=self.settings.codex_memory_root,
            conveyor_progress_mode="compact",
            conveyor_session_enabled=False,
            conveyor_max_jobs_per_hour=100,
            conveyor_max_pending_jobs=10,
            chat_history_turns=5,
            agent_parallel_jobs=1,
        )

        # start() raises
        chat_id = "run-start-error"
        sid = f"web:web-console:{chat_id}"
        port = WebOutbound(settings, sid, is_codex=False, prompt="坏任务")
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id=chat_id, message_id=None, text="坏任务")
        port.persist_request(msg)

        class FailingRunner:
            name = "codex"

            def __init__(self):
                self.settings = settings
                self.current_job = None

            async def start(self, *_args, **_kwargs):
                raise RuntimeError("runner offline")

        queue = JobQueue(max_length=10)
        queue.configure(settings, runner=None, recover=False)
        with patch("handlers.job_queue.get_job_queue", return_value=queue):
            asyncio.run(submit_codex_job(msg, port, FailingRunner(), mode=JobMode.RUN, prompt="坏任务", wait=True))

        rows = self._saved_rows(sid)
        self.assertEqual([r[:2] for r in rows], [("user", "chat"), ("assistant", "codex")])
        self.assertIn("现在不能开始：runner offline", rows[1][2])

        # AgentContextDenied after enqueue
        chat_id2 = "run-denied-error"
        sid2 = f"web:web-console:{chat_id2}"
        port2 = WebOutbound(settings, sid2, is_codex=False, prompt="被拒任务")
        msg2 = InboundMessage(channel="web", operator_id="web-console", chat_id=chat_id2, message_id=None, text="被拒任务")
        port2.persist_request(msg2)
        queue2 = JobQueue(max_length=10)
        queue2.configure(settings, runner=None, recover=False)
        with patch("handlers.job_queue.get_job_queue", return_value=queue2), \
                patch("conveyor.agents.agent_context.enabled", return_value=True), \
                patch(
                    "conveyor.agents.agent_context.for_request",
                    side_effect=[None, agent_context.AgentContextDenied("archived")],
                ):
            asyncio.run(submit_codex_job(msg2, port2, FailingRunner(), mode=JobMode.RUN, prompt="被拒任务", wait=True))

        self.assertEqual(
            self._saved_rows(sid2),
            [("user", "chat", "被拒任务"), ("assistant", "codex", "agent identity denied")],
        )

    def test_goal_web_driver_saves_every_notice_including_repeats(self):
        from conveyor.web.console.outbound import WebOutbound
        from conveyor.web.web_chat import _goal_web_driver

        chat_id = "goal-many-notices"
        sid = f"web:web-console:{chat_id}"
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id=chat_id, message_id=None, text="/goal x")
        WebOutbound(self.settings, sid, prompt="/goal x").persist_request(msg)

        driver = _goal_web_driver(msg, self.settings, runner=None)
        asyncio.run(driver.notify("第1轮进展"))
        asyncio.run(driver.notify("第1轮进展"))
        asyncio.run(driver.notify("最终报告"))

        self.assertEqual(
            self._saved_rows(sid),
            [
                ("user", "chat", "/goal x"),
                ("assistant", "chat", "第1轮进展"),
                ("assistant", "chat", "第1轮进展"),
                ("assistant", "chat", "最终报告"),
            ],
        )

    def test_decide_tool_approval_reports_real_executed_and_status(self):
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.tools.confirm import get_pending

        # Reject blocked by another surface already approving.
        a1 = create_pending("notes.add", "one", "web-console", "c1", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="approved"):
            res = asyncio.run(decide_tool_approval(a1, False, self.settings))
        self.assertEqual(res["status"], "already_decided")
        self.assertIs(res["executed"], False)
        self.assertIn("已批准", res["result"])
        self.assertIsNone(get_pending(a1.token))

        # Reject blocked because relay store is unavailable; action stays pending.
        a2 = create_pending("notes.add", "two", "web-console", "c2", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="unavailable"):
            res = asyncio.run(decide_tool_approval(a2, False, self.settings))
        self.assertEqual(res["status"], "unavailable")
        self.assertIs(res["executed"], False)
        self.assertIn("暂时不可验证", res["result"])
        self.assertIsNotNone(get_pending(a2.token))

        # Normal reject executes the rejection.
        with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            res = asyncio.run(decide_tool_approval(a2, False, self.settings))
        self.assertEqual(res["status"], "rejected")
        self.assertIs(res["executed"], True)
        self.assertIsNone(get_pending(a2.token))

        # Approve where tool raises reports accepted + executed=False.
        a3 = create_pending("service_restart", "nginx", "web-console", "c3", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"), \
             patch("handlers.tools.runner.run_tool", AsyncMock(side_effect=RuntimeError("boom"))):
            res = asyncio.run(decide_tool_approval(a3, True, self.settings))
        self.assertEqual(res["status"], "accepted")
        self.assertIs(res["executed"], False)
        self.assertIn("执行失败", res["result"])

        # Approve where tool succeeds reports accepted + executed=True.
        a4 = create_pending("notes.add", "four", "web-console", "c4", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"), \
             patch("handlers.tools.runner.run_tool", AsyncMock(return_value="saved")):
            res = asyncio.run(decide_tool_approval(a4, True, self.settings))
        self.assertEqual(res["status"], "accepted")
        self.assertIs(res["executed"], True)

        # Approve denied by agent allowlist reports executed=False.
        a5 = create_pending("notes.add", "five", "web-console", "c5", "web")
        with patch("conveyor.agents.named_agents.tool_allowed", return_value=False):
            res = asyncio.run(decide_tool_approval(a5, True, self.settings))
        self.assertEqual(res["status"], "accepted")
        self.assertIs(res["executed"], False)
        self.assertEqual(res["result"], "agent tool denied")

        # Approve blocked because outbound draft is missing keeps pending alive.
        a6 = create_pending("email.send", "a@b.com | s | b", "web-console", "c6", "web")
        with patch("conveyor.channels.outbound_draft_cards.is_draft_token", return_value=False), \
             patch("conveyor.channels.outbound_draft_cards.enabled", return_value=True), \
             patch("conveyor.channels.outbound_draft_cards.is_outbound", return_value=True):
            res = asyncio.run(decide_tool_approval(a6, True, self.settings))
        self.assertEqual(res["status"], "unavailable")
        self.assertIs(res["executed"], False)
        self.assertIn("Outbound draft unavailable", res["result"])
        self.assertIsNotNone(get_pending(a6.token))

    def test_decide_job_approval_propagates_executed_flag(self):
        from conveyor.core.action_result import ActionResult
        from runner.operators.jobs import apply_job

        conn = self.control._connect()
        try:
            with conn:
                conn.executemany(
                    """INSERT INTO web_approvals (id, job_id, action, status, created_at, expires_at)
                       VALUES (?, 'job-exec', 'apply', 'pending', '2026-01-01T00:00:00Z', ?)""",
                    [
                        ("job-dirty-1", time.time() + 300),
                        ("job-ok-1", time.time() + 300),
                        ("job-rej-1", time.time() + 300),
                    ],
                )
        finally:
            conn.close()

        fake_runner = SimpleNamespace(
            apply_job=AsyncMock(return_value=ActionResult(
                "Main workspace has uncommitted changes. I will not apply over a dirty repo.",
                ok=False,
            )),
        )
        old_runner = self.control.runner
        self.control.runner = fake_runner
        try:
            with patch.object(self.control, "get_job", return_value=SimpleNamespace(id="job-exec")), \
                 patch.object(self.control, "_worktree", return_value=Path("/tmp/nonexistent-wt")):
                dirty = asyncio.run(self.control.decide_approval("job-dirty-1", True))
                self.assertEqual(dirty["status"], "accepted")
                self.assertIs(dirty["executed"], False)
                self.assertIn("uncommitted changes", dirty["result"])

                fake_runner.apply_job = AsyncMock(return_value=ActionResult("Applied job-exec.", ok=True))
                applied = asyncio.run(self.control.decide_approval("job-ok-1", True))
                self.assertEqual(applied["status"], "accepted")
                self.assertIs(applied["executed"], True)

                rejected = asyncio.run(self.control.decide_approval("job-rej-1", False))
                self.assertEqual(rejected["status"], "rejected")
                self.assertIs(rejected["executed"], True)
        finally:
            self.control.runner = old_runner

        missing = asyncio.run(apply_job(SimpleNamespace(settings=self.settings), "j-missing", None))
        self.assertIs(missing.ok, False)

    def test_pi_chat_stream_emits_queue_job_id(self):
        from runner import JobMode, JobState

        with tempfile.TemporaryDirectory() as tmp:
            runner_settings = SimpleNamespace(
                codex_memory_root=Path(tmp),
                conveyor_progress_mode="compact",
                conveyor_session_enabled=False,
                conveyor_max_jobs_per_hour=100,
                conveyor_max_pending_jobs=10,
                chat_history_turns=5,
                agent_parallel_jobs=1,
            )
            queue = JobQueue(max_length=10)
            queue.configure(runner_settings, runner=None, recover=False)

            class StubPiRunner:
                name = "pi"

                def __init__(self):
                    self.settings = runner_settings
                    self.current_job = None

                async def start(self, _mode, _prompt, on_progress, **_options):
                    await on_progress("处理完成")
                    return SimpleNamespace(
                        id="runtime-pi-1",
                        state=JobState.COMPLETED,
                        summary="处理完成",
                        error=None,
                        last_event=None,
                        mode=JobMode.RUN,
                    )

            old_runner = self.control.runner
            self.control.runner = StubPiRunner()
            try:
                with patch("handlers.job_queue.get_job_queue", return_value=queue):
                    status, events = self.request_sse("/api/chat", {"message": "帮我跑一下检查"})
            finally:
                self.control.runner = old_runner

            self.assertEqual(status, 200)
            job_events = [data for name, data in events if name == "job"]
            self.assertEqual(len(job_events), 1, events)
            stored_jobs = queue.list_jobs(10)
            self.assertEqual(len(stored_jobs), 1)
            self.assertEqual(job_events[0]["job_id"], stored_jobs[0]["id"])
            self.assertEqual(events[-1], ("done", {"outcome": "answered"}))

    def test_cancelled_job_leaves_calm_notice_and_cancelled_queue_state(self):
        from handlers.job_queue import QueueJobState
        from runner import JobMode, JobState

        with tempfile.TemporaryDirectory() as tmp:
            runner_settings = SimpleNamespace(
                codex_memory_root=Path(tmp),
                conveyor_progress_mode="compact",
                conveyor_session_enabled=False,
                conveyor_max_jobs_per_hour=100,
                conveyor_max_pending_jobs=10,
                chat_history_turns=5,
                agent_parallel_jobs=1,
            )
            queue = JobQueue(max_length=10)
            queue.configure(runner_settings, runner=None, recover=False)
            chat_id = "job-cancelled-notice"
            port, msg = self._web_port(chat_id, "跑一个很久的命令")
            cancelled_job = SimpleNamespace(
                id="runtime-cancel-1",
                state=JobState.CANCELLED,
                summary="",
                error="cancelled",
                last_event=None,
                mode=JobMode.RUN,
            )

            class StubCancelRunner:
                name = "pi"

                def __init__(self):
                    self.settings = runner_settings
                    self.current_job = cancelled_job

                async def start(self, _mode, _prompt, _on_progress, **_options):
                    return cancelled_job

            from handlers.jobs import _execute_codex_job

            runner = StubCancelRunner()

            async def run_scenario():
                ok, _, queued = await queue.enqueue("run", "跑一个很久的命令", msg, port, runner)
                self.assertTrue(ok)
                await queue.dequeue(require_idle=True)
                await _execute_codex_job(msg, port, runner, JobMode.RUN, "跑一个很久的命令", queue_job_id=queued.id)
                return queued.id

            with patch("handlers.job_queue.get_job_queue", return_value=queue):
                queued_id = asyncio.run(run_scenario())

            events = self._drain(port)
            self.assertIn(("message", {"text": "已停止。", "kind": "notice"}), events)
            self.assertFalse(any("failure" in data for name, data in events if name == "message"))

            _, body = self.request("GET", f"/api/chat/history?session_id=web:web-console:{chat_id}")
            self.assertEqual(body["messages"][-1]["role"], "assistant")
            self.assertEqual(body["messages"][-1]["text"], "已停止。")
            self.assertEqual(body["messages"][-1]["kind"], "notice")

            stored = asyncio.run(queue.get_job(queued_id))
            self.assertEqual(stored.state, QueueJobState.CANCELLED)

    def test_queued_pi_chat_stream_emits_queued_done_outcome(self):
        from runner import JobMode

        with tempfile.TemporaryDirectory() as tmp:
            runner_settings = SimpleNamespace(
                codex_memory_root=Path(tmp),
                conveyor_progress_mode="compact",
                conveyor_session_enabled=False,
                conveyor_max_jobs_per_hour=100,
                conveyor_max_pending_jobs=10,
                chat_history_turns=5,
                agent_parallel_jobs=1,
            )
            queue = JobQueue(max_length=10)
            queue.configure(runner_settings, runner=None, recover=False)
            blocker_port, blocker_msg = self._web_port("blocker-chat", "先跑一个")

            class StubPiRunner:
                name = "pi"

                def __init__(self):
                    self.settings = runner_settings
                    self.current_job = None

            runner = StubPiRunner()

            async def enqueue_blocker():
                ok, _, _ = await queue.enqueue("run", "先跑一个", blocker_msg, blocker_port, runner)
                self.assertTrue(ok)
                await queue.dequeue(require_idle=True)

            asyncio.run(enqueue_blocker())

            old_runner = self.control.runner
            self.control.runner = runner
            try:
                with patch("handlers.job_queue.get_job_queue", return_value=queue):
                    status, events = self.request_sse("/api/chat", {"message": "排队的消息"})
            finally:
                self.control.runner = old_runner

            self.assertEqual(status, 200)
            job_events = [data for name, data in events if name == "job"]
            self.assertEqual(len(job_events), 1, events)
            self.assertEqual(events[-1], ("done", {"outcome": "queued"}))

    def test_cancel_queued_web_job_with_port_records_notice_once(self):
        chat_id = "queued-cancel-with-port"
        port, msg = self._web_port(chat_id, "排队的任务")
        runner = SimpleNamespace(settings=self.settings, name="pi", current_job=None)

        async def enqueue():
            ok, queue_msg, queued = await self.queue.enqueue("run", "排队的任务", msg, port, runner)
            self.assertTrue(ok)
            await port.note_queued(msg, queue_msg)
            return queued.id

        job_id = asyncio.run(enqueue())
        self._drain(port)

        status, body = self.request("POST", f"/api/jobs/{job_id}/cancel")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertIn(("message", {"text": "已停止。", "kind": "notice"}), self._drain(port))

        status2, _ = self.request("POST", f"/api/jobs/{job_id}/cancel")
        self.assertEqual(status2, 409)

        _, history = self.request("GET", f"/api/chat/history?session_id=web:web-console:{chat_id}")
        notices = [m for m in history["messages"] if m.get("kind") == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(history["messages"][-1]["role"], "assistant")
        self.assertEqual(history["messages"][-1]["text"], "已停止。")
        self.assertEqual(history["messages"][-1]["kind"], "notice")

    def test_cancel_queued_web_job_without_port_records_notice_under_chat_session(self):
        chat_id = "topic-queued-cancel-no-port"
        port, msg = self._web_port(chat_id, "重启前排队的任务")
        runner = SimpleNamespace(settings=self.settings, name="pi", current_job=None)
        refinement_session = f"web:web-console:{chat_id}:conversation:conv123"

        async def enqueue():
            with patch(
                "conveyor.agents.agent_conversations.refinement_id",
                return_value=refinement_session,
            ):
                ok, queue_msg, queued = await self.queue.enqueue("run", "重启前排队的任务", msg, port, runner)
            self.assertTrue(ok)
            await port.note_queued(msg, queue_msg)
            return queued.id

        job_id = asyncio.run(enqueue())
        # Simulate a restart: the SQLite row remains, the in-memory port is gone.
        self.queue._memory_references.pop(job_id, None)

        status, body = self.request("POST", f"/api/jobs/{job_id}/cancel")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

        _, history = self.request("GET", f"/api/chat/history?session_id=web:web-console:{chat_id}")
        notices = [m for m in history["messages"] if m.get("kind") == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(history["messages"][-1]["role"], "assistant")
        self.assertEqual(history["messages"][-1]["text"], "已停止。")
        self.assertEqual(history["messages"][-1]["kind"], "notice")

        _, ref_history = self.request("GET", f"/api/chat/history?session_id={refinement_session}")
        self.assertEqual(ref_history["messages"], [])

    def test_cancel_queued_telegram_job_leaves_no_notice(self):
        calls = []

        class StubTelegramPort:
            async def send_notice(self, msg, text):
                calls.append((msg.channel, text))

        msg = InboundMessage(channel="telegram", operator_id="tg-user", chat_id="tg-queued-cancel",
                             message_id=None, text="tg job")
        runner = SimpleNamespace(settings=self.settings, name="pi", current_job=None)

        async def enqueue():
            ok, _, queued = await self.queue.enqueue("run", "tg job", msg, StubTelegramPort(), runner)
            self.assertTrue(ok)
            return queued.id

        job_id = asyncio.run(enqueue())
        status, body = self.request("POST", f"/api/jobs/{job_id}/cancel")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(calls, [])

        _, history = self.request("GET", "/api/chat/history?session_id=telegram:tg-user:tg-queued-cancel")
        self.assertEqual(history["messages"], [])

    def test_cancel_queued_web_job_failed_cancel_leaves_no_notice(self):
        chat_id = "queued-cancel-failed"
        port, msg = self._web_port(chat_id, "马上开始的任务")
        runner = SimpleNamespace(settings=self.settings, name="pi", current_job=None)

        async def enqueue():
            ok, queue_msg, queued = await self.queue.enqueue("run", "马上开始的任务", msg, port, runner)
            self.assertTrue(ok)
            await port.note_queued(msg, queue_msg)
            return queued.id

        job_id = asyncio.run(enqueue())
        try:
            with patch.object(
                self.queue, "cancel",
                new=AsyncMock(return_value=(False, f"队列任务 {job_id} 已开始执行")),
            ):
                status, body = self.request("POST", f"/api/jobs/{job_id}/cancel")
            self.assertEqual(status, 409)
            self.assertFalse(body["ok"])
            _, history = self.request("GET", f"/api/chat/history?session_id=web:web-console:{chat_id}")
            self.assertEqual([m for m in history["messages"] if m.get("kind") == "notice"], [])
        finally:
            asyncio.run(self.queue.cancel(job_id))

    def test_cancel_queued_web_job_storage_error_keeps_cancel_successful(self):
        chat_id = "queued-cancel-storage-error"
        port, msg = self._web_port(chat_id, "存储失败的任务")
        runner = SimpleNamespace(settings=self.settings, name="pi", current_job=None)

        async def enqueue():
            ok, _, queued = await self.queue.enqueue("run", "存储失败的任务", msg, port, runner)
            self.assertTrue(ok)
            return queued.id

        job_id = asyncio.run(enqueue())
        self.queue._memory_references.pop(job_id, None)

        with patch("conveyor.web.web_control.get_transcript_store", side_effect=RuntimeError("disk full")):
            status, body = self.request("POST", f"/api/jobs/{job_id}/cancel")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_console_card_reply_is_recorded_in_session_without_duplicate_transcript(self):
        from conveyor.agents.intents.delivery import _emit_card_reply
        from conveyor.web import web_chat
        from handlers.session import get_recent_turns

        chat_id = "card-session-record"
        prompt = "帮我创建一个项目 sim-pomodoro"
        card_text = "已创建项目 sim-pomodoro（空的 Git 仓库），可以开始了。"
        card = {"id": "card-1", "title": "项目已创建", "text": card_text, "buttons": []}
        port, msg = self._web_port(chat_id, prompt)

        async def handle_card(_msg, p, _settings, _prompt):
            _emit_card_reply(p, _msg, card_text, card)
            return True

        with patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                patch("conveyor.agents.goal_loop.parse_goal_command", return_value=None), \
                patch("conveyor.agents.chat_intents.maybe_handle_web_chat", new=handle_card):
            asyncio.run(web_chat.run_web_chat(msg, port, self.settings, None, prompt))

        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["user"], prompt)
        self.assertEqual(turns[0]["assistant"], card_text)
        self.assertEqual(turns[0]["kind"], "action_card")
        self.assertEqual(
            self._saved_rows(port.durable_session_id),
            [("user", "chat", prompt), ("assistant", "action_card", card_text)],
        )

    def test_ordinary_chat_answer_is_recorded_once_in_session_and_transcript(self):
        from conveyor.web import web_chat
        from handlers.session import get_recent_turns

        chat_id = "chat-once-session"
        prompt = "解释一下二分查找"
        port, msg = self._web_port(chat_id, prompt)

        async def stub_stream(_config, _messages):
            yield "每次将查找区间折半。[[CONFIDENCE: high]]"

        old_tools = self.settings.chat_tools_enabled
        self.settings.chat_tools_enabled = False
        try:
            with patch("runner.chat_client.stream_chat", new=stub_stream), \
                    patch("conveyor.agents.main_router.maybe_route", new=AsyncMock(return_value=False)), \
                    patch("handlers.intent.computer_chat_route", return_value=None), \
                    patch("handlers.chat.routes_to_agent", return_value=False), \
                    patch("handlers.chat.readonly_host_tool", return_value=None), \
                    patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                    patch("conveyor.automation.overnight_chat.route", return_value=None), \
                    patch("handlers.intent.project_progress_route", return_value=None), \
                    patch("conveyor.agents.goal_loop.parse_goal_command", return_value=None), \
                    patch("conveyor.agents.chat_intents.maybe_handle_web_chat", new=AsyncMock(return_value=False)):
                asyncio.run(web_chat.run_web_chat(msg, port, self.settings, None, prompt))
        finally:
            self.settings.chat_tools_enabled = old_tools

        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["user"], prompt)
        self.assertEqual(turns[0]["assistant"], "每次将查找区间折半。")
        self.assertEqual(turns[0]["kind"], "chat")
        self.assertEqual(
            self._saved_rows(port.durable_session_id),
            [("user", "chat", prompt), ("assistant", "chat", "每次将查找区间折半。")],
        )

    def test_finished_job_is_recorded_once_in_session_and_transcript(self):
        from conveyor.web import web_chat
        from handlers.session import get_recent_turns
        from runner import JobState

        settings = SimpleNamespace(
            codex_memory_root=self.settings.codex_memory_root,
            conveyor_progress_mode="compact",
            conveyor_session_enabled=True,
            conveyor_session_max_turns=20,
            conveyor_max_jobs_per_hour=100,
            conveyor_max_pending_jobs=10,
            chat_history_turns=5,
            agent_parallel_jobs=1,
        )
        chat_id = "job-once-session"
        prompt = "修复构建脚本"
        port, msg = self._web_port(chat_id, prompt)
        port.settings = settings
        job = SimpleNamespace(
            id="job-once-1", state=JobState.COMPLETED, summary="已修复构建脚本",
            error=None, last_event=None,
        )

        class StubRunner:
            name = "pi"

            def __init__(self, runner_settings):
                self.settings = runner_settings
                self.current_job = None

            async def start(self, _mode, _prompt, _on_progress, **_options):
                return job

        queue = JobQueue(max_length=10)
        queue.configure(settings, runner=None, recover=False)
        with patch("handlers.job_queue.get_job_queue", return_value=queue), \
                patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                patch("conveyor.agents.goal_loop.parse_goal_command", return_value=None), \
                patch("conveyor.agents.chat_intents.maybe_handle_web_chat", new=AsyncMock(return_value=False)), \
                patch("conveyor.automation.overnight_chat.route", return_value=None), \
                patch("handlers.intent.project_progress_route", return_value=None), \
                patch("handlers.intent.computer_chat_route", return_value=None), \
                patch("handlers.chat.destructive_approval_or_reply", return_value=(None, None)):
            asyncio.run(web_chat.run_web_chat(msg, port, settings, StubRunner(settings), prompt))

        turns = get_recent_turns(settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["user"], prompt)
        self.assertEqual(turns[0]["assistant"], "已修复构建脚本")
        self.assertEqual(turns[0]["kind"], "codex")
        self.assertEqual(
            self._saved_rows(port.durable_session_id),
            [("user", "chat", prompt), ("assistant", "chat", "已修复构建脚本")],
        )

    def test_console_errors_notices_placeholders_supwt_and_write_failure(self):
        from conveyor.agents.intents.delivery import _emit_card_reply, _emit_decider_notice
        from conveyor.web import web_chat
        from handlers.session import get_recent_turns
        from runner.chat_client import ChatError

        # 1. Provider error is not recorded
        port_err, msg_err = self._web_port("skip-err-session", "会失败的问题")

        async def failing_stream(_config, _messages):
            raise ChatError("Cannot connect to host bad.invalid")
            yield  # pragma: no cover

        old_tools = self.settings.chat_tools_enabled
        self.settings.chat_tools_enabled = False
        try:
            with patch("runner.chat_client.stream_chat", new=failing_stream), \
                    patch("conveyor.agents.main_router.maybe_route", new=AsyncMock(return_value=False)), \
                    patch("handlers.intent.computer_chat_route", return_value=None), \
                    patch("handlers.chat.routes_to_agent", return_value=False), \
                    patch("handlers.chat.readonly_host_tool", return_value=None), \
                    patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                    patch("conveyor.automation.overnight_chat.route", return_value=None), \
                    patch("handlers.intent.project_progress_route", return_value=None), \
                    patch("conveyor.agents.goal_loop.parse_goal_command", return_value=None), \
                    patch("conveyor.agents.chat_intents.maybe_handle_web_chat", new=AsyncMock(return_value=False)):
                asyncio.run(web_chat.run_web_chat(msg_err, port_err, self.settings, None, "会失败的问题"))
        finally:
            self.settings.chat_tools_enabled = old_tools
        self.assertEqual(get_recent_turns(self.settings, msg_err), [])

        # 2. Notice and failure-shaped goal reply are not recorded
        port_notice, msg_notice = self._web_port("skip-notice-session", "通知")

        async def emit_notice_only(_msg, p, _settings, _prompt):
            _emit_decider_notice(p, _msg, "理解指令暂时用不了")
            return True

        with patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                patch("conveyor.agents.goal_loop.parse_goal_command", return_value=None), \
                patch("conveyor.agents.chat_intents.maybe_handle_web_chat", new=emit_notice_only):
            asyncio.run(web_chat.run_web_chat(msg_notice, port_notice, self.settings, None, "通知"))
        self.assertEqual(get_recent_turns(self.settings, msg_notice), [])

        port_fail_goal, msg_fail_goal = self._web_port("skip-goal-err-session", "/goal bad")
        with patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                patch("conveyor.agents.goal_loop.parse_goal_command", return_value=("start", "bad")), \
                patch("conveyor.agents.goal_loop.handle_goal_command", new=AsyncMock(return_value="出错了：目标无效")):
            asyncio.run(web_chat.run_web_chat(msg_fail_goal, port_fail_goal, self.settings, None, "/goal bad"))
        self.assertEqual(get_recent_turns(self.settings, msg_fail_goal), [])

        # 3. Placeholder reply is not recorded
        port_ph, msg_ph = self._web_port("skip-placeholder-session", "/goal wait")
        with patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                patch("conveyor.agents.goal_loop.parse_goal_command", return_value=("start", "wait")), \
                patch("conveyor.agents.goal_loop.handle_goal_command", new=AsyncMock(return_value="⏳ 收到，处理中...")):
            asyncio.run(web_chat.run_web_chat(msg_ph, port_ph, self.settings, None, "/goal wait"))
        self.assertEqual(get_recent_turns(self.settings, msg_ph), [])

        # 4. Supervisor task conversation (supwt-) is not recorded
        port_sup, msg_sup = self._web_port("supwt-no-session", "讨论需求")

        async def fake_sup(_msg, p, _settings, _prompt):
            await p.deliver_final(_msg, p.placeholder_id, "只读回复")
            p.emit("done", {"outcome": "answered"})

        with patch("conveyor.web.web_chat._run_supervisor_chat", new=fake_sup):
            asyncio.run(web_chat.run_web_chat(msg_sup, port_sup, self.settings, None, "讨论需求"))
        self.assertEqual(get_recent_turns(self.settings, msg_sup), [])

        # 5. Session write failure does not break the reply
        port_wf, msg_wf = self._web_port("write-fail-session", "建项目")
        card = {"id": "card-wf", "title": "项目已创建", "text": "已创建项目 demo", "buttons": []}

        async def handle_card_wf(_msg, p, _settings, _prompt):
            _emit_card_reply(p, _msg, "已创建项目 demo", card)
            return True

        with patch("handlers.tools.runner.try_resolve_confirmation", new=AsyncMock(return_value=False)), \
                patch("conveyor.agents.goal_loop.parse_goal_command", return_value=None), \
                patch("conveyor.agents.chat_intents.maybe_handle_web_chat", new=handle_card_wf), \
                patch("handlers.session.append_turn", side_effect=RuntimeError("disk full")):
            asyncio.run(web_chat.run_web_chat(msg_wf, port_wf, self.settings, None, "建项目"))
        events = self._drain(port_wf)
        self.assertEqual([e[0] for e in events], ["message", "done"])
        self.assertEqual(events[0][1]["text"], "已创建项目 demo")
        self.assertEqual(events[1][1]["outcome"], "answered")

    def test_decided_tool_approval_is_recorded_in_session_without_duplicate_transcript(self):
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.session import get_recent_turns

        # Approved tool call is recorded once in session and transcript
        a_ok = create_pending("notes.add", "remember milk", "web-console", "ap-ok", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"), \
                patch("handlers.tools.runner.run_tool", AsyncMock(return_value="已记下：remember milk")):
            res = asyncio.run(decide_tool_approval(a_ok, True, self.settings))
        self.assertEqual(res["status"], "accepted")
        msg_ok = InboundMessage(channel="web", operator_id="web-console", chat_id="ap-ok", message_id=None, text="")
        turns_ok = get_recent_turns(self.settings, msg_ok)
        self.assertEqual(len(turns_ok), 1)
        self.assertEqual(turns_ok[0]["user"], "确认：notes.add remember milk")
        self.assertEqual(turns_ok[0]["assistant"], "已记下：remember milk")
        self.assertEqual(turns_ok[0]["kind"], "tool_result")
        self.assertEqual(
            self._saved_rows("web:web-console:ap-ok"),
            [("assistant", "tool_result", "已记下：remember milk")],
        )

        # Rejected approval is recorded once
        a_no = create_pending("notes.add", "skip this", "web-console", "ap-no", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            res = asyncio.run(decide_tool_approval(a_no, False, self.settings))
        self.assertEqual(res["status"], "rejected")
        msg_no = InboundMessage(channel="web", operator_id="web-console", chat_id="ap-no", message_id=None, text="")
        turns_no = get_recent_turns(self.settings, msg_no)
        self.assertEqual(len(turns_no), 1)
        self.assertEqual(turns_no[0]["user"], "取消：notes.add skip this")
        self.assertIn("已取消: notes.add", turns_no[0]["assistant"])
        self.assertEqual(len(self._saved_rows("web:web-console:ap-no")), 1)

        # Failed approved tool is recorded in session; supwt- approval is not
        a_err = create_pending("service_restart", "nginx", "web-console", "ap-err", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"), \
                patch("handlers.tools.runner.run_tool", AsyncMock(side_effect=RuntimeError("boom"))):
            asyncio.run(decide_tool_approval(a_err, True, self.settings))
        msg_err = InboundMessage(channel="web", operator_id="web-console", chat_id="ap-err", message_id=None, text="")
        turns_err = get_recent_turns(self.settings, msg_err)
        self.assertEqual(len(turns_err), 1)
        self.assertEqual(turns_err[0]["user"], "确认：service_restart nginx")
        self.assertIn("执行失败", turns_err[0]["assistant"])
        self.assertEqual(turns_err[0]["kind"], "tool_result")
        self.assertEqual(len(self._saved_rows("web:web-console:ap-err")), 1)

        a_sup = create_pending("notes.add", "sup", "web-console", "supwt-ap", "web")
        with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"), \
                patch("handlers.tools.runner.run_tool", AsyncMock(return_value="saved")):
            asyncio.run(decide_tool_approval(a_sup, True, self.settings))
        msg_sup = InboundMessage(channel="web", operator_id="web-console", chat_id="supwt-ap", message_id=None, text="")
        self.assertEqual(get_recent_turns(self.settings, msg_sup), [])


if __name__ == "__main__":
    unittest.main()
