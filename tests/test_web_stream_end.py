from __future__ import annotations

import asyncio
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conveyor.entrypoints.web_console import WebConsoleHandler, WebConsoleServer
from conveyor.web.console import streams


TOKEN = "test-token-0123456789-abcdefghijklmnopqrstuvwxyz"
# URL-encoded superscript two. str.isdigit() accepts it; int() does not.
SUPERSCRIPT_TWO = "%C2%B2"


class Control:
    def __init__(self, settings: SimpleNamespace) -> None:
        self.settings = settings
        self.raise_on_runner = False
        self.events_raise = False

    @property
    def runner(self):
        if self.raise_on_runner:
            raise sqlite3.OperationalError("database is locked")
        return None

    def get_job(self, job_id: str):
        if job_id == "q1":
            return {"id": "q1", "state": "running"}
        return None

    def events(self, job_id: str, after: int = 0, limit: int = 200):
        if self.events_raise:
            raise sqlite3.OperationalError("database is locked")
        if job_id == "q1" and after < 1:
            return [{
                "schema_version": 1,
                "event_id": "event-1",
                "sequence": 1,
                "timestamp": "2026-01-01T00:00:00Z",
                "kind": "task.started",
                "job_id": "q1",
                "payload": {},
            }]
        return []


class WebStreamEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.settings = SimpleNamespace(
            codex_memory_root=Path(cls.tmp.name),
            routines_enabled=True,
            webhooks_enabled=True,
            hooks_enabled=True,
            memory_v2_enabled=True,
            long_term_memory_enabled=True,
            conveyor_chat_mode="auto",
            conveyor_chat_api_key="test-key",
            conveyor_chat_model="test-model",
            chat_mode="auto",
            chat_api_key="test-key",
            chat_model="test-model",
        )
        cls.control = Control(cls.settings)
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
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.loop.call_soon_threadsafe(cls.loop.stop)
        cls.loop_thread.join(timeout=2)
        cls.server_thread.join(timeout=2)
        cls.tmp.cleanup()

    def setUp(self) -> None:
        self.control.raise_on_runner = False
        self.control.events_raise = False

    def open(self, method: str, path: str, body: dict | None = None, *, timeout: float = 2):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        headers = {"Authorization": f"Bearer {TOKEN}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        connection = resp.getheader("Connection") or ""
        status = resp.status
        conn.close()
        return status, connection, raw

    def request_json(self, method: str, path: str, body: dict | None = None):
        status, _connection, raw = self.open(method, path, body)
        payload = json.loads(raw.decode() or "null")
        return status, payload

    def test_deadline_constant_stays_900(self) -> None:
        self.assertEqual(streams.STREAM_EVENTS_DEADLINE_SECONDS, 900)

    def test_event_stream_sends_close_and_one_event(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        conn.request(
            "GET", "/api/events/stream?job_id=q1&after=0",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual((resp.getheader("Connection") or "").lower(), "close")
        chunk = b"".join(resp.readline() for _ in range(4))
        conn.close()
        self.assertIn(b"event-1", chunk)

    def test_event_stream_ends_when_deadline_passes(self) -> None:
        with patch.object(streams, "STREAM_EVENTS_DEADLINE_SECONDS", 0):
            status, connection, raw = self.open("GET", "/api/events/stream?job_id=q1&after=0")
        self.assertEqual(status, 200)
        self.assertEqual(connection.lower(), "close")
        self.assertEqual(raw, b"")
        self.assertNotIn(b"internal error", raw)

    def test_event_stream_error_after_headers_ends_without_json(self) -> None:
        self.control.events_raise = True
        try:
            with self.assertLogs("conveyor.web", level="ERROR") as caught:
                status, connection, raw = self.open("GET", "/api/events/stream?job_id=q1&after=0")
        finally:
            self.control.events_raise = False
        self.assertEqual(status, 200)
        self.assertEqual(connection.lower(), "close")
        self.assertEqual(raw, b"")
        self.assertNotIn(b"internal error", raw)
        self.assertTrue(any("Event stream failed" in line for line in caught.output))
        self.assertFalse(any("GET request failed" in line for line in caught.output))

    def test_chat_stream_error_after_headers_ends_without_json(self) -> None:
        self.control.raise_on_runner = True
        try:
            with patch("handlers.chat.chat_enabled", return_value=True), \
                    self.assertLogs("conveyor.web", level="ERROR") as caught:
                status, connection, raw = self.open(
                    "POST", "/api/chat", {"message": "hello"}, timeout=5,
                )
        finally:
            self.control.raise_on_runner = False
        self.assertEqual(status, 200)
        self.assertEqual(connection.lower(), "close")
        self.assertIn(b"event: session", raw)
        self.assertNotIn(b"internal error", raw)
        self.assertNotIn(b"HTTP/1.1 500", raw)
        self.assertTrue(any("Chat stream failed" in line for line in caught.output))
        self.assertFalse(any("POST request failed" in line for line in caught.output))

    def test_superscript_ids_match_other_bad_ids(self) -> None:
        cases = (
            ("PUT", "/api/memory/nope", f"/api/memory/{SUPERSCRIPT_TWO}", {"text": "x"}),
            ("DELETE", "/api/memory/nope", f"/api/memory/{SUPERSCRIPT_TWO}", None),
            ("PUT", "/api/memory/notes/nope", f"/api/memory/notes/{SUPERSCRIPT_TWO}", {"text": "x"}),
            ("DELETE", "/api/memory/notes/nope", f"/api/memory/notes/{SUPERSCRIPT_TWO}", None),
            ("DELETE", "/api/routines/nope", f"/api/routines/{SUPERSCRIPT_TWO}", None),
            ("DELETE", "/api/routines/nope/hook", f"/api/routines/{SUPERSCRIPT_TWO}/hook", None),
            ("POST", "/api/routines/nope/pause", f"/api/routines/{SUPERSCRIPT_TWO}/pause", {}),
            ("POST", "/api/routines/nope/resume", f"/api/routines/{SUPERSCRIPT_TWO}/resume", {}),
            ("POST", "/api/routines/nope/run", f"/api/routines/{SUPERSCRIPT_TWO}/run", {}),
            ("POST", "/api/routines/nope/hook", f"/api/routines/{SUPERSCRIPT_TWO}/hook", {}),
            ("POST", "/api/inbox/nope/read", f"/api/inbox/{SUPERSCRIPT_TWO}/read", {}),
        )
        for method, plain, superscript, body in cases:
            with self.subTest(method=method, path=superscript):
                plain_status, plain_body = self.request_json(method, plain, body)
                bad_status, bad_body = self.request_json(method, superscript, body)
                self.assertIn(plain_status, (400, 404))
                self.assertEqual(bad_status, plain_status)
                self.assertEqual(bad_body, plain_body)
                self.assertNotEqual(bad_status, 500)
