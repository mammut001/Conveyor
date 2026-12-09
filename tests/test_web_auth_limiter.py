from __future__ import annotations

import asyncio
import http.client
import json
import os
import threading
import unittest
from unittest.mock import patch

from conveyor.entrypoints.web_console import AuthFailureLimiter, WebConsoleHandler, WebConsoleServer


TOKEN = "test-token-0123456789-abcdefghijklmnopqrstuvwxyz"
WRONG_TOKEN = "wrong-token-0123456789-abcdefghijklmnopqrstuvwxyz"
LIMITER_ENV = {
    "CONVEYOR_WEB_AUTH_MAX_FAILURES": "3",
    "CONVEYOR_WEB_AUTH_WINDOW_SECONDS": "60",
}
PATH = "/api/system/status"


class AuthFailureLimiterUnitTests(unittest.TestCase):
    def test_blocks_only_after_max_failures(self) -> None:
        limiter = AuthFailureLimiter(max_failures=3, window_seconds=60)
        self.assertFalse(limiter.blocked("a"))
        self.assertEqual(limiter.record_failure("a"), 1)
        self.assertEqual(limiter.record_failure("a"), 2)
        self.assertFalse(limiter.blocked("a"))
        self.assertEqual(limiter.record_failure("a"), 3)
        self.assertTrue(limiter.blocked("a"))

    def test_clear_resets_failure_count(self) -> None:
        limiter = AuthFailureLimiter(max_failures=3, window_seconds=60)
        limiter.record_failure("a")
        limiter.record_failure("a")
        limiter.clear("a")
        self.assertFalse(limiter.blocked("a"))
        limiter.record_failure("a")
        limiter.record_failure("a")
        self.assertFalse(limiter.blocked("a"))
        limiter.record_failure("a")
        self.assertTrue(limiter.blocked("a"))

    def test_clear_unknown_key_is_harmless(self) -> None:
        limiter = AuthFailureLimiter(max_failures=3, window_seconds=60)
        limiter.clear("never-seen")
        self.assertFalse(limiter.blocked("never-seen"))

    def test_failures_older_than_window_stop_counting(self) -> None:
        clock = [0.0]
        with patch("conveyor.entrypoints.web_console.time.monotonic", side_effect=lambda: clock[0]):
            limiter = AuthFailureLimiter(max_failures=3, window_seconds=60)
            clock[0] = 0.0
            limiter.record_failure("a")
            clock[0] = 10.0
            limiter.record_failure("a")
            clock[0] = 20.0
            limiter.record_failure("a")
            self.assertTrue(limiter.blocked("a"))

            # At t=65 the failure from t=0 is 65s old (outside the 60s window),
            # so only two failures remain and the client is unblocked.
            clock[0] = 65.0
            self.assertFalse(limiter.blocked("a"))
            self.assertEqual(limiter.record_failure("a"), 3)
            self.assertTrue(limiter.blocked("a"))

            # Once everything ages out, the count goes back to zero.
            clock[0] = 200.0
            self.assertFalse(limiter.blocked("a"))
            self.assertEqual(limiter.record_failure("a"), 1)

    def test_keys_are_independent(self) -> None:
        limiter = AuthFailureLimiter(max_failures=2, window_seconds=60)
        limiter.record_failure("10.0.0.1")
        limiter.record_failure("10.0.0.1")
        self.assertTrue(limiter.blocked("10.0.0.1"))
        self.assertFalse(limiter.blocked("10.0.0.2"))
        self.assertEqual(limiter.record_failure("10.0.0.2"), 1)
        self.assertFalse(limiter.blocked("10.0.0.2"))

    def test_max_failures_below_one_is_clamped_to_one(self) -> None:
        for bad in (0, -5):
            with self.subTest(max_failures=bad):
                limiter = AuthFailureLimiter(max_failures=bad, window_seconds=60)
                self.assertEqual(limiter.max_failures, 1)
                self.assertFalse(limiter.blocked("a"))
                limiter.record_failure("a")
                self.assertTrue(limiter.blocked("a"))


class WebAuthLimiterHttpTests(unittest.TestCase):
    """Real HTTP requests against a WebConsoleServer on 127.0.0.1 with a small limiter."""

    def setUp(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()
        # The limiter reads its settings from the environment in WebConsoleServer.__init__,
        # so the env is patched only while the server is being constructed.
        with patch.dict(os.environ, LIMITER_ENV):
            self.server = WebConsoleServer(
                ("127.0.0.1", 0),
                WebConsoleHandler,
                control=FakeControl(),
                loop=self.loop,
                token=TOKEN,
            )
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=2)
        self.loop.close()

    def request(self, authorization: str | None):
        """Send GET PATH with the given Authorization header value (None = no header).

        Returns (status, headers, json_body). The connection is closed every time.
        """
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {}
            if authorization is not None:
                headers["Authorization"] = authorization
            connection.request("GET", PATH, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            payload = json.loads(raw or b"{}")
            return response.status, response, payload
        finally:
            connection.close()

    def bearer(self, token: str) -> str:
        return f"Bearer {token}"

    def test_wrong_token_is_401_until_limit_then_429_with_retry_after(self) -> None:
        for attempt in range(3):
            with self.subTest(attempt=attempt + 1):
                status, _response, body = self.request(self.bearer(WRONG_TOKEN))
                self.assertEqual(status, 401)
                self.assertEqual(body, {"error": "unauthorized"})

        status, response, body = self.request(self.bearer(WRONG_TOKEN))
        self.assertEqual(status, 429)
        self.assertEqual(response.getheader("Retry-After"), "60")
        self.assertEqual(body, {"error": "too many failed attempts"})

    def test_blocked_client_is_refused_even_with_correct_token(self) -> None:
        # The block is keyed by client address, not by token. Behind the tailnet
        # portal every browser reaches the server from 127.0.0.1, so one client's
        # failures also lock out a correct-token request from another browser.
        for _ in range(3):
            self.request(self.bearer(WRONG_TOKEN))

        status, response, body = self.request(self.bearer(TOKEN))
        self.assertEqual(status, 429)
        self.assertEqual(response.getheader("Retry-After"), "60")
        self.assertEqual(body, {"error": "too many failed attempts"})

    def test_correct_token_clears_failure_count(self) -> None:
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 401)
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 401)

        status, _response, body = self.request(self.bearer(TOKEN))
        self.assertEqual(status, 200)
        self.assertIn("uptime_seconds", body)

        # The success reset the count, so two more failures are still 401, not 429.
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 401)
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 401)

        # The third failure after the reset is still answered 401 (it is the request
        # that records the failure); the next request is refused with 429.
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 401)
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 429)

    def test_missing_authorization_header_counts_as_failure(self) -> None:
        for attempt in range(3):
            with self.subTest(attempt=attempt + 1):
                status, _response, body = self.request(None)
                self.assertEqual(status, 401)
                self.assertEqual(body, {"error": "unauthorized"})

        status, response, body = self.request(None)
        self.assertEqual(status, 429)
        self.assertEqual(response.getheader("Retry-After"), "60")
        self.assertEqual(body, {"error": "too many failed attempts"})

    def test_missing_and_wrong_headers_share_one_failure_count(self) -> None:
        self.assertEqual(self.request(None)[0], 401)
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 401)
        self.assertEqual(self.request(None)[0], 401)
        self.assertEqual(self.request(self.bearer(WRONG_TOKEN))[0], 429)


class FakeControl:
    def system_status(self):
        return {"uptime_seconds": 1, "queue": {"depth": 0}}


if __name__ == "__main__":
    unittest.main()
