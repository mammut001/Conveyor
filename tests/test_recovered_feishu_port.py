"""Recovered Feishu jobs must reach the live channel without re-running the bot.

`conveyor.entrypoints.feishu_bot` runs as ``__main__`` under systemd, so any
``from conveyor.entrypoints.feishu_bot import ...`` executed the entrypoint a
second time: its channel holder was empty and it reconfigured the shared job
queue with a second runner.
"""
from __future__ import annotations

import ast
import asyncio
import http.client
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from channel import feishu_live  # noqa: E402
from channel.types import InboundMessage  # noqa: E402
from conveyor.channels import feishu_text_api  # noqa: E402
from handlers.jobs import RecoveredOutboundPort  # noqa: E402

_MSG = InboundMessage(
    channel="feishu",
    operator_id="ou_user",
    chat_id="oc_chat",
    message_id="om_parent",
    text="",
)


class _SendResult:
    ok = True
    message_id = "om_sent"
    error = ""


class _HttpAnswer:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeFeishuHttp:
    """Answers the token call, then the given answer per msg_type."""

    def __init__(self, answers: dict[str, dict] | None = None) -> None:
        self.answers = answers or {}
        self.posts: list[tuple[str, dict]] = []

    def __call__(self, request, timeout=None):
        if request.full_url == feishu_text_api.TOKEN_URL:
            return _HttpAnswer({"code": 0, "tenant_access_token": "t-token"})
        body = json.loads(request.data.decode("utf-8"))
        self.posts.append((request.full_url, body))
        return _HttpAnswer(self.answers.get(body["msg_type"], {"code": 0, "data": {"message_id": "om_http"}}))


class FakeChannel:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object, object]] = []

    async def send(self, chat_id, payload, opts=None):
        self.sent.append((chat_id, payload, opts))
        return _SendResult()


class RecoveredFeishuPortTests(unittest.TestCase):
    def tearDown(self) -> None:
        feishu_live.set_channel(None)

    def test_send_new_and_send_card_reach_the_live_channel(self) -> None:
        channel = FakeChannel()
        feishu_live.set_channel(channel)
        port = RecoveredOutboundPort("feishu", "oc_chat", SimpleNamespace())

        message_id = asyncio.run(port.send_new(_MSG, "任务已完成"))
        self.assertEqual(message_id, "om_sent")
        self.assertEqual(len(channel.sent), 1)
        self.assertEqual(channel.sent[0][0], "oc_chat")

        card = {"header": {"title": {"content": "完成"}},
                "elements": [{"tag": "markdown", "content": "任务已完成"}]}
        self.assertEqual(asyncio.run(port.send_card(_MSG, card)), "om_sent")
        self.assertEqual(len(channel.sent), 2)
        self.assertEqual(channel.sent[1][1], card)

    def test_send_new_without_channel_returns_none(self) -> None:
        feishu_live.set_channel(None)
        port = RecoveredOutboundPort("feishu", "oc_chat", SimpleNamespace())
        with patch.object(feishu_text_api, "send_text") as send_text:
            self.assertIsNone(asyncio.run(port.send_new(_MSG, "任务已完成")))
        send_text.assert_not_called()

    def test_send_new_without_channel_goes_through_the_http_api(self) -> None:
        feishu_live.set_channel(None)
        settings = SimpleNamespace(lark_app_id="cli_test", lark_app_secret="sec_test")
        port = RecoveredOutboundPort("feishu", "oc_chat", settings)
        http = FakeFeishuHttp()
        with patch.object(feishu_text_api.urllib.request, "urlopen", http):
            message_id = asyncio.run(port.send_new(_MSG, "任务已完成"))
        self.assertEqual(message_id, "recovered-msg-id")
        self.assertEqual(len(http.posts), 1)
        url, body = http.posts[0]
        self.assertIn("receive_id_type=chat_id", url)
        self.assertEqual(body["receive_id"], "oc_chat")
        self.assertEqual(body["msg_type"], "text")
        self.assertEqual(json.loads(body["content"]), {"text": "任务已完成"})

    def test_send_card_without_channel_is_posted_as_an_interactive_message(self) -> None:
        feishu_live.set_channel(None)
        settings = SimpleNamespace(lark_app_id="cli_test", lark_app_secret="sec_test")
        port = RecoveredOutboundPort("feishu", "oc_chat", settings)
        card = {"header": {"title": {"content": "完成"}},
                "elements": [{"tag": "markdown", "content": "任务已完成"}]}
        http = FakeFeishuHttp()
        with patch.object(feishu_text_api.urllib.request, "urlopen", http):
            self.assertEqual(asyncio.run(port.send_card(_MSG, card)), "om_http")
        self.assertEqual(len(http.posts), 1)
        url, body = http.posts[0]
        self.assertIn("receive_id_type=chat_id", url)
        self.assertEqual(body["receive_id"], "oc_chat")
        self.assertEqual(body["msg_type"], "interactive")
        self.assertEqual(json.loads(body["content"]), card)

    def test_a_rejected_http_card_falls_back_to_text(self) -> None:
        feishu_live.set_channel(None)
        settings = SimpleNamespace(lark_app_id="cli_test", lark_app_secret="sec_test")
        port = RecoveredOutboundPort("feishu", "oc_chat", settings)
        card = {"header": {"title": {"content": "完成"}},
                "elements": [{"tag": "markdown", "content": "任务已完成"}]}
        http = FakeFeishuHttp({"interactive": {"code": 230001, "msg": "card rejected"}})
        with patch.object(feishu_text_api.urllib.request, "urlopen", http):
            self.assertEqual(asyncio.run(port.send_card(_MSG, card)), "recovered-msg-id")
        kinds = [body["msg_type"] for _url, body in http.posts]
        self.assertEqual(kinds, ["interactive", "text"])
        sent_text = json.loads(http.posts[1][1]["content"])["text"]
        self.assertIn("完成", sent_text)
        self.assertIn("任务已完成", sent_text)

    def test_card_timeout_retries_card_with_same_uuid_instead_of_text_fallback(self) -> None:
        feishu_live.set_channel(None)
        settings = SimpleNamespace(lark_app_id="cli_test", lark_app_secret="sec_test")
        port = RecoveredOutboundPort("feishu", "oc_chat", settings)
        card = {"header": {"title": {"content": "完成"}},
                "elements": [{"tag": "markdown", "content": "任务已完成"}]}
        posts: list[tuple[str, dict]] = []

        def flaky_http(request, timeout=None):
            if request.full_url == feishu_text_api.TOKEN_URL:
                return _HttpAnswer({"code": 0, "tenant_access_token": "t-token"})
            body = json.loads(request.data.decode("utf-8"))
            posts.append((request.full_url, body))
            if len(posts) == 1:
                raise TimeoutError("timed out")
            return _HttpAnswer({"code": 0, "data": {"message_id": "om_card_retry"}})

        with patch.object(feishu_text_api.urllib.request, "urlopen", flaky_http), \
             patch.object(feishu_text_api.time, "sleep"):
            self.assertEqual(asyncio.run(port.send_card(_MSG, card)), "om_card_retry")
        self.assertEqual([body["msg_type"] for _url, body in posts], ["interactive", "interactive"])
        self.assertEqual(posts[0][1]["uuid"], posts[1][1]["uuid"])

    def test_dropped_card_connection_retries_card_not_text(self) -> None:
        """A connection Feishu closes after accepting the card must not become a text copy."""
        settings = SimpleNamespace(lark_app_id="cli_test", lark_app_secret="sec_test")
        card = {"header": {"title": {"content": "完成"}},
                "elements": [{"tag": "markdown", "content": "任务已完成"}]}
        cases = [
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            ConnectionResetError(104, "Connection reset by peer"),
            http.client.IncompleteRead(b"{"),
        ]
        for err in cases:
            with self.subTest(err=type(err).__name__):
                feishu_live.set_channel(None)
                port = RecoveredOutboundPort("feishu", "oc_chat", settings)
                posts: list[tuple[str, dict]] = []

                def flaky_http(request, timeout=None, err=err):
                    if request.full_url == feishu_text_api.TOKEN_URL:
                        return _HttpAnswer({"code": 0, "tenant_access_token": "t-token"})
                    body = json.loads(request.data.decode("utf-8"))
                    posts.append((request.full_url, body))
                    if len(posts) == 1:
                        raise err
                    return _HttpAnswer({"code": 0, "data": {"message_id": "om_card_retry"}})

                with patch.object(feishu_text_api.urllib.request, "urlopen", flaky_http), \
                     patch.object(feishu_text_api.time, "sleep"):
                    self.assertEqual(asyncio.run(port.send_card(_MSG, card)), "om_card_retry")
                self.assertEqual([body["msg_type"] for _url, body in posts], ["interactive", "interactive"])
                self.assertEqual(posts[0][1]["uuid"], posts[1][1]["uuid"])

    def test_unreadable_card_answer_retries_card_with_same_uuid(self) -> None:
        settings = SimpleNamespace(lark_app_id="cli_test", lark_app_secret="sec_test")
        port = RecoveredOutboundPort("feishu", "oc_chat", settings)
        card = {"header": {"title": {"content": "完成"}},
                "elements": [{"tag": "markdown", "content": "任务已完成"}]}
        posts: list[tuple[str, dict]] = []

        class _GarbledAnswer(_HttpAnswer):
            def __init__(self) -> None:
                self._body = b"<html>502 Bad Gateway</html>"

        def garbled_then_ok(request, timeout=None):
            if request.full_url == feishu_text_api.TOKEN_URL:
                return _HttpAnswer({"code": 0, "tenant_access_token": "t-token"})
            body = json.loads(request.data.decode("utf-8"))
            posts.append((request.full_url, body))
            if len(posts) == 1:
                return _GarbledAnswer()
            return _HttpAnswer({"code": 0, "data": {"message_id": "om_card_retry"}})

        with patch.object(feishu_text_api.urllib.request, "urlopen", garbled_then_ok), \
             patch.object(feishu_text_api.time, "sleep"):
            self.assertEqual(asyncio.run(port.send_card(_MSG, card)), "om_card_retry")
        self.assertEqual([body["msg_type"] for _url, body in posts], ["interactive", "interactive"])
        self.assertEqual(posts[0][1]["uuid"], posts[1][1]["uuid"])


_SUBPROCESS_CHECK = """
import asyncio, runpy, sys
from types import SimpleNamespace

sys.path.insert(0, {root!r})

# Production shape: the entrypoint runs as __main__ (python -m), so its
# globals live under another name and only main() publishes the channel.
ns = runpy.run_path({entrypoint!r}, run_name="feishu_bot_live")

from channel import feishu_live
from channel.types import InboundMessage
from handlers.jobs import RecoveredOutboundPort
from handlers.job_queue import get_job_queue


class Result:
    ok = True
    message_id = "om_sent"
    error = ""


class Channel:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, payload, opts=None):
        self.sent.append(payload)
        return Result()


channel = Channel()
feishu_live.set_channel(channel)
live_runner = get_job_queue()._runner
msg = InboundMessage(channel="feishu", operator_id="ou_user", chat_id="oc_chat",
                     message_id=None, text="")
message_id = asyncio.run(
    RecoveredOutboundPort("feishu", "oc_chat", ns["settings"]).send_new(msg, "hi"))

assert message_id == "om_sent", message_id
assert len(channel.sent) == 1, channel.sent
assert "conveyor.entrypoints.feishu_bot" not in sys.modules
assert get_job_queue()._runner is live_runner
print("OK")
"""


class RecoveredFeishuImportIsolationTests(unittest.TestCase):
    def test_send_new_does_not_import_the_entrypoint_or_swap_the_runner(self) -> None:
        env = dict(os.environ)
        env.update({
            "LARK_APP_ID": "cli_test",
            "LARK_APP_SECRET": "sec_test",
            "LARK_ALLOWED_OPEN_ID": "ou_test_user",
        })
        code = _SUBPROCESS_CHECK.format(
            root=str(ROOT),
            entrypoint=str(ROOT / "conveyor/entrypoints/feishu_bot.py"),
        )
        cp = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=60, env=env, cwd=str(ROOT),
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("OK", cp.stdout)


class HandlersDoNotImportEntrypointsTests(unittest.TestCase):
    def test_no_handlers_module_imports_conveyor_entrypoints(self) -> None:
        offenders = []
        for path in sorted((ROOT / "handlers").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                if any(name == "conveyor.entrypoints" or name.startswith("conveyor.entrypoints.")
                       for name in names):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
