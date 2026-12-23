"""Tests for conveyor.channels.feishu_text_api — HTTP-only Feishu text delivery."""
from __future__ import annotations

import json
from unittest.mock import patch
import unittest

from conveyor.channels import feishu_text_api


class _Response:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeFeishu:
    """Records every POST; answers token calls then per-message answers."""

    def __init__(self, message_answers: list[dict], token_answer: dict | None = None):
        self.message_answers = list(message_answers)
        self.token_answer = token_answer or {"code": 0, "tenant_access_token": "t-fake-token"}
        self.token_calls = 0
        self.message_calls: list[dict] = []

    def __call__(self, request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        if request.full_url == feishu_text_api.TOKEN_URL:
            self.token_calls += 1
            return _Response(self.token_answer)
        self.message_calls.append({"url": request.full_url, "body": body,
                                   "headers": dict(request.headers)})
        return _Response(self.message_answers.pop(0) if self.message_answers else {"code": 0})


class TestFeishuTextApi(unittest.TestCase):
    def _send(self, fake: _FakeFeishu, receive_id: str, text: str = "hi") -> bool:
        with patch.object(feishu_text_api.urllib.request, "urlopen", fake), \
             patch.object(feishu_text_api.time, "sleep"):
            return feishu_text_api.send_text("app-id", "app-secret", receive_id, text)

    def test_receive_id_type_from_prefix(self):
        cases = [
            ("ou_abc", "open_id"),
            ("oc_abc", "chat_id"),
            ("on_abc", "union_id"),
            ("user@example.com", "email"),
            ("plain-id", "user_id"),
            ("", "chat_id"),
        ]
        for receive_id, expected in cases:
            with self.subTest(receive_id=receive_id):
                fake = _FakeFeishu([])
                self.assertTrue(self._send(fake, receive_id))
                call = fake.message_calls[0]
                self.assertIn(f"receive_id_type={expected}", call["url"])
                self.assertEqual(call["body"]["receive_id"], receive_id)
                self.assertEqual(call["headers"]["Authorization"], "Bearer t-fake-token")
                self.assertEqual(call["body"]["msg_type"], "text")
                self.assertEqual(json.loads(call["body"]["content"]), {"text": "hi"})

    def test_http_200_with_nonzero_code_is_failure(self):
        fake = _FakeFeishu([{"code": 230002, "msg": "bot not in chat"}])
        self.assertFalse(self._send(fake, "oc_chat"))

    def test_missing_token_is_failure(self):
        fake = _FakeFeishu([], token_answer={"code": 10003, "msg": "invalid app_secret"})
        self.assertFalse(self._send(fake, "oc_chat"))
        self.assertEqual(fake.message_calls, [])

    def test_long_text_splits_and_keeps_every_character(self):
        text = ("y" * 99 + "\n") * 38
        fake = _FakeFeishu([{"code": 0}, {"code": 0}])
        self.assertTrue(self._send(fake, "oc_chat", text))
        self.assertEqual(len(fake.message_calls), 2)
        chunks = [json.loads(call["body"]["content"])["text"] for call in fake.message_calls]
        self.assertTrue(all(len(chunk) <= 3500 for chunk in chunks))
        # Splitting drops the newline it breaks at, so re-joining must give the
        # original text back.
        self.assertEqual("\n".join(chunks), text)

    def test_retry_reuses_the_uuid(self):
        fake = _FakeFeishu([{"code": 99991402, "msg": "rate limited"}, {"code": 0}])
        self.assertTrue(self._send(fake, "oc_chat"))
        self.assertEqual(len(fake.message_calls), 2)
        uuids = {call["body"]["uuid"] for call in fake.message_calls}
        self.assertEqual(len(uuids), 1)

    def test_retry_gives_up_after_three_attempts(self):
        fake = _FakeFeishu([{"code": 99991402}, {"code": 99991402}, {"code": 99991402}])
        self.assertFalse(self._send(fake, "oc_chat"))
        self.assertEqual(len(fake.message_calls), 3)

    def test_non_retryable_code_is_not_retried(self):
        fake = _FakeFeishu([{"code": 230001}])
        self.assertFalse(self._send(fake, "oc_chat"))
        self.assertEqual(len(fake.message_calls), 1)

    def test_secret_and_token_never_logged(self):
        fake = _FakeFeishu([{"code": 230002}, {"code": 0}])
        with self.assertLogs("conveyor.channels.feishu_text_api", level="DEBUG") as logs:
            self._send(fake, "oc_chat")
            self._send(fake, "oc_chat")
        joined = "\n".join(logs.output)
        self.assertNotIn("app-secret", joined)
        self.assertNotIn("t-fake-token", joined)


if __name__ == "__main__":
    unittest.main()
