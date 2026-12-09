"""Chat calls survive a provider that rejects ``temperature``; HTTP errors keep the provider message."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from runner import chat_client
from runner.chat_client import ChatConfig, ChatError, _is_temperature_rejection, complete_chat, stream_chat

KEY = "placeholder-chat-key"
MODEL = "claude-sonnet-5-5"
REJECTION = {
    "error": {
        "code": "invalid_request_error",
        "message": "`temperature` is deprecated for this model.",
        "type": "invalid_request_error",
        "param": None,
    }
}


def _answer(payload: dict) -> tuple[int, str, bytes]:
    if payload["stream"]:
        body = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
        return 200, "text/event-stream", body.encode()
    body = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
    return 200, "application/json", json.dumps(body).encode()


def _reject_temperature(payload: dict) -> tuple[int, str, bytes]:
    if "temperature" in payload:
        return 400, "application/json", json.dumps(REJECTION).encode()
    return _answer(payload)


def _fail_other_reason(payload: dict) -> tuple[int, str, bytes]:
    body = {"error": {"message": f"model not found for key {KEY}", "type": "invalid_request_error"}}
    return 400, "application/json", json.dumps(body).encode()


def _server_error(payload: dict) -> tuple[int, str, bytes]:
    return 500, "text/plain", b"upstream exploded"


class Provider(BaseHTTPRequestHandler):
    route = staticmethod(_answer)
    seen: list[dict] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Provider.seen.append(payload)
        status, ctype, body = Provider.route(payload)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TemperatureRejectionHelperTests(unittest.TestCase):
    def test_detects_only_a_400_that_names_temperature_and_a_rejection_hint(self):
        deprecated = json.dumps(REJECTION)
        self.assertTrue(_is_temperature_rejection(400, deprecated))
        self.assertTrue(_is_temperature_rejection(400, "TEMPERATURE is Not Supported here"))
        self.assertFalse(_is_temperature_rejection(500, deprecated))
        self.assertFalse(_is_temperature_rejection(400, "model not found"))
        self.assertFalse(_is_temperature_rejection(400, "temperature must be a number"))


class ChatTemperatureFallbackTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        chat_client._TEMPERATURE_REJECTED.clear()
        Provider.route = staticmethod(_answer)
        Provider.seen = []

    def tearDown(self):
        chat_client._TEMPERATURE_REJECTED.clear()
        Provider.route = staticmethod(_answer)
        Provider.seen = []

    def config(self, model: str = MODEL) -> ChatConfig:
        return ChatConfig(base_url=f"http://127.0.0.1:{self.server.server_port}", api_key=KEY, model=model, timeout=5)

    async def collect(self, config: ChatConfig) -> str:
        return "".join([piece async for piece in stream_chat(config, [{"role": "user", "content": "hi"}])])

    async def test_completion_retries_once_without_temperature_and_remembers_it(self):
        Provider.route = staticmethod(_reject_temperature)
        message = await complete_chat(self.config(), [{"role": "user", "content": "hi"}])
        self.assertEqual(message["content"], "ok")
        self.assertEqual(len(Provider.seen), 2)
        self.assertIn("temperature", Provider.seen[0])
        self.assertNotIn("temperature", Provider.seen[1])

        # The rejection is remembered: the next call drops temperature on its first request.
        Provider.seen = []
        await complete_chat(self.config(), [{"role": "user", "content": "again"}])
        self.assertEqual(len(Provider.seen), 1)
        self.assertNotIn("temperature", Provider.seen[0])

    async def test_stream_retries_once_without_temperature_and_remembers_it(self):
        Provider.route = staticmethod(_reject_temperature)
        self.assertEqual(await self.collect(self.config()), "ok")
        self.assertEqual(len(Provider.seen), 2)
        self.assertIn("temperature", Provider.seen[0])
        self.assertNotIn("temperature", Provider.seen[1])

        Provider.seen = []
        self.assertEqual(await self.collect(self.config()), "ok")
        self.assertEqual(len(Provider.seen), 1)
        self.assertNotIn("temperature", Provider.seen[0])

    async def test_rejection_memory_is_per_base_url_and_model(self):
        Provider.route = staticmethod(_reject_temperature)
        await complete_chat(self.config(), [{"role": "user", "content": "hi"}])
        Provider.seen = []
        # A different model on the same provider still gets temperature on the first request.
        await complete_chat(self.config(model="other-model"), [{"role": "user", "content": "hi"}])
        self.assertIn("temperature", Provider.seen[0])

    async def test_other_400_is_not_retried_and_keeps_provider_message(self):
        Provider.route = staticmethod(_fail_other_reason)
        with self.assertRaises(ChatError) as ctx:
            await complete_chat(self.config(), [{"role": "user", "content": "hi"}])
        text = str(ctx.exception)
        self.assertTrue(text.startswith("HTTP 400"), text)
        self.assertIn("model not found", text)
        self.assertEqual(len(Provider.seen), 1)
        self.assertNotIn(KEY, text)

    async def test_stream_other_400_is_not_retried_and_keeps_provider_message(self):
        Provider.route = staticmethod(_fail_other_reason)
        with self.assertRaises(ChatError) as ctx:
            await self.collect(self.config())
        text = str(ctx.exception)
        self.assertTrue(text.startswith("HTTP 400"), text)
        self.assertIn("model not found", text)
        self.assertEqual(len(Provider.seen), 1)
        self.assertNotIn(KEY, text)

    async def test_api_key_never_appears_in_error_text(self):
        Provider.route = staticmethod(_fail_other_reason)  # provider echoes the key back in its body
        with self.assertRaises(ChatError) as completion:
            await complete_chat(self.config(), [{"role": "user", "content": "hi"}])
        with self.assertRaises(ChatError) as streamed:
            await self.collect(self.config())
        self.assertNotIn(KEY, str(completion.exception))
        self.assertNotIn(KEY, str(streamed.exception))

    async def test_non_400_errors_are_not_retried_and_keep_their_code(self):
        Provider.route = staticmethod(_server_error)
        with self.assertRaises(ChatError) as completion:
            await complete_chat(self.config(), [{"role": "user", "content": "hi"}])
        self.assertTrue(str(completion.exception).startswith("HTTP 500"), str(completion.exception))
        self.assertIn("upstream exploded", str(completion.exception))
        self.assertEqual(len(Provider.seen), 1)

        Provider.seen = []
        with self.assertRaises(ChatError) as streamed:
            await self.collect(self.config())
        self.assertTrue(str(streamed.exception).startswith("HTTP 500"), str(streamed.exception))
        self.assertEqual(len(Provider.seen), 1)


if __name__ == "__main__":
    unittest.main()
