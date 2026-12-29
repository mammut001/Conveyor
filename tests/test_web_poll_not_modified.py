"""Conditional 304 responses for the polled Web Console lists."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import http.client
import json
import re
import threading
import types
import unittest
from unittest.mock import patch

from conveyor.entrypoints import web_console

TOKEN = "t" * 40
ETAG_RE = re.compile(r'^W/"[0-9a-f]{32}"$')
SECURITY_HEADERS = (
    "Cache-Control",
    "X-Content-Type-Options",
    "X-Frame-Options",
    "Referrer-Policy",
    "Content-Security-Policy",
)


def _etag_for(body: bytes) -> str:
    return f'W/"{hashlib.sha256(body).hexdigest()[:32]}"'


class _Control:
    def __init__(self) -> None:
        self.settings = types.SimpleNamespace(agent_supervisor_enabled=True)
        self.jobs = [
            {"id": f"job-{i}", "state": "completed", "prompt": "x" * 200}
            for i in range(20)
        ]
        self.sessions = [{"id": "web-a", "title": "Session"}]
        self.agents = {
            "enabled": True,
            "agents": [{"id": "default", "name": "Default", "status": "idle"}],
        }

    def list_jobs(self, limit: int = 100):
        return [dict(item) for item in self.jobs[: int(limit)]]

    def list_sessions(self):
        return [dict(item) for item in self.sessions]

    def list_agents(self):
        return {
            "enabled": self.agents["enabled"],
            "agents": [dict(item) for item in self.agents["agents"]],
        }

    def get_job(self, job_id: str):
        for item in self.jobs:
            if item["id"] == job_id:
                return dict(item)
        return None

    def nodes(self):
        return [{"id": "vps", "status": "online"}]


class PollNotModifiedTests(unittest.TestCase):
    def setUp(self) -> None:
        from conveyor.entrypoints.web_console import WebConsoleHandler, WebConsoleServer

        loop = asyncio.new_event_loop()
        loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
        loop_thread.start()
        self.control = _Control()
        self.server = WebConsoleServer(
            ("127.0.0.1", 0), WebConsoleHandler, control=self.control, loop=loop, token=TOKEN,
        )
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            self.server.shutdown()
            self.server.server_close()
            loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=2)
            thread.join(timeout=2)

        self.addCleanup(stop)

    def _headers(
        self,
        *,
        accept_encoding: str | None = None,
        etag: str | None = None,
        authorized: bool = True,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if authorized:
            headers["Authorization"] = f"Bearer {TOKEN}"
        if accept_encoding is not None:
            headers["Accept-Encoding"] = accept_encoding
        if etag is not None:
            headers["If-None-Match"] = etag
        return headers

    def _get(
        self,
        conn: http.client.HTTPConnection,
        path: str,
        **kwargs: object,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        conn.request("GET", path, headers=self._headers(**kwargs))  # type: ignore[arg-type]
        response = conn.getresponse()
        body = response.read()
        return response.status, response.headers, body

    def _connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)

    def test_request_queue_holds_a_poll_burst(self) -> None:
        self.assertEqual(web_console.WebConsoleServer.request_queue_size, 128)
        self.assertEqual(self.server.request_queue_size, 128)

    def test_unchanged_list_is_304_and_the_connection_stays_usable(self) -> None:
        conn = self._connect()
        self.addCleanup(conn.close)
        status, headers, body = self._get(conn, "/api/jobs")
        self.assertEqual(status, 200)
        self.assertGreater(len(body), 1024)
        self.assertIsNone(headers.get("Content-Encoding"))
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        etag = headers.get("ETag")
        self.assertRegex(etag or "", ETAG_RE)
        self.assertEqual(etag, _etag_for(body))
        self.assertEqual(json.loads(body)["jobs"][0]["id"], "job-0")

        status, headers, body = self._get(conn, "/api/jobs", etag=etag)
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("Content-Length"), "0")
        self.assertEqual(headers.get("ETag"), etag)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIsNone(headers.get("Content-Encoding"))
        self.assertIsNone(headers.get("Vary"))
        for name in SECURITY_HEADERS:
            self.assertTrue(headers.get(name), name)

        status, headers, body = self._get(conn, "/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"sessions": [{"id": "web-a", "title": "Session"}]})
        session_etag = headers.get("ETag")
        self.assertRegex(session_etag or "", ETAG_RE)
        self.assertNotEqual(session_etag, etag)

        status, headers, body = self._get(conn, "/api/sessions", etag=session_etag)
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("Content-Length"), "0")
        self.assertEqual(headers.get("ETag"), session_etag)

        status, headers, body = self._get(conn, "/api/agents")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["agents"][0]["id"], "default")
        agent_etag = headers.get("ETag")
        self.assertRegex(agent_etag or "", ETAG_RE)

        status, headers, body = self._get(conn, "/api/agents", etag=agent_etag)
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("ETag"), agent_etag)
        self.assertEqual(headers.get("Content-Length"), "0")

        # A later read on the same connection is still a complete response.
        status, headers, body = self._get(conn, "/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("ETag"), etag)
        self.assertEqual(json.loads(body)["jobs"][0]["id"], "job-0")

    def test_changed_job_list_returns_200_with_a_new_etag(self) -> None:
        conn = self._connect()
        self.addCleanup(conn.close)
        _, headers, _ = self._get(conn, "/api/jobs")
        previous = headers.get("ETag")
        self.control.jobs[0]["state"] = "running"
        status, headers, body = self._get(conn, "/api/jobs", etag=previous)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["jobs"][0]["state"], "running")
        new_etag = headers.get("ETag")
        self.assertRegex(new_etag or "", ETAG_RE)
        self.assertEqual(new_etag, _etag_for(body))
        self.assertNotEqual(new_etag, previous)

        status, headers, body = self._get(conn, "/api/jobs", etag=new_etag)
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("ETag"), new_etag)
        self.assertEqual(headers.get("Content-Length"), "0")

    def test_missing_token_is_still_unauthorized(self) -> None:
        conn = self._connect()
        self.addCleanup(conn.close)
        _, headers, _ = self._get(conn, "/api/jobs")
        etag = headers.get("ETag")
        for path in ("/api/jobs", "/api/sessions", "/api/agents"):
            with self.subTest(path=path):
                status, response_headers, body = self._get(
                    conn, path, etag=etag, authorized=False,
                )
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(body), {"error": "unauthorized"})
                self.assertIsNone(response_headers.get("ETag"))

    def test_gzip_and_plain_clients_share_the_etag(self) -> None:
        plain = self._connect()
        gzip_conn = self._connect()
        self.addCleanup(plain.close)
        self.addCleanup(gzip_conn.close)

        status, plain_headers, plain_body = self._get(plain, "/api/jobs")
        self.assertEqual(status, 200)
        status, gzip_headers, gzip_body = self._get(
            gzip_conn, "/api/jobs", accept_encoding="gzip",
        )
        self.assertEqual(status, 200)
        self.assertEqual(gzip_headers.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip_headers.get("Vary"), "Accept-Encoding")
        self.assertEqual(gzip_headers.get("Cache-Control"), "no-store")
        decoded = gzip.decompress(gzip_body)
        self.assertEqual(decoded, plain_body)
        etag = plain_headers.get("ETag")
        self.assertEqual(etag, _etag_for(plain_body))
        self.assertEqual(gzip_headers.get("ETag"), etag)

        status, headers, body = self._get(plain, "/api/jobs", etag=etag)
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("Content-Length"), "0")
        self.assertIsNone(headers.get("Vary"))
        self.assertIsNone(headers.get("Content-Encoding"))
        for name in SECURITY_HEADERS:
            self.assertEqual(headers.get(name), plain_headers.get(name), name)

        status, headers, body = self._get(
            gzip_conn, "/api/jobs", accept_encoding="gzip", etag=etag,
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("Content-Length"), "0")
        self.assertEqual(headers.get("ETag"), etag)
        self.assertEqual(headers.get("Vary"), "Accept-Encoding")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIsNone(headers.get("Content-Encoding"))
        for name in SECURITY_HEADERS:
            self.assertEqual(headers.get(name), gzip_headers.get(name), name)

        status, headers, body = self._get(gzip_conn, "/api/jobs", accept_encoding="gzip")
        self.assertEqual(status, 200)
        self.assertEqual(gzip.decompress(body), plain_body)
        self.assertEqual(headers.get("ETag"), etag)

        status, _, body = self._get(plain, "/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["sessions"][0]["id"], "web-a")

    def test_other_routes_have_no_etag(self) -> None:
        conn = self._connect()
        self.addCleanup(conn.close)
        for path in ("/api/nodes", "/api/jobs/job-0", "/api/health"):
            with self.subTest(path=path):
                authorized = path != "/api/health"
                status, headers, body = self._get(conn, path, authorized=authorized)
                self.assertEqual(status, 200)
                self.assertIsNone(headers.get("ETag"))
                self.assertTrue(body)

    def test_supervisor_lists_are_conditional_and_errors_have_no_etag(self) -> None:
        from conveyor.agents import supervisor_goals, supervisor_service

        repos = [{"id": "repo-1", "name": "Conveyor"}]
        tasks = [{"id": "task-1", "state": "running", "goal": "Fix poll"}]
        goals = [{"id": "goal-1", "state": "running", "title": "Ship"}]
        conn = self._connect()
        self.addCleanup(conn.close)

        with (
            patch.object(supervisor_service, "list_repositories", side_effect=lambda *a, **kw: [dict(r) for r in repos]),
            patch.object(supervisor_service, "list_scoped_tasks", side_effect=lambda *a, **kw: [dict(t) for t in tasks]),
            patch.object(supervisor_goals, "list_goals", side_effect=lambda *a, **kw: [dict(g) for g in goals]),
        ):
            cases = (
                ("/api/supervisor/repositories", repos, "name", "Conveyor 2"),
                ("/api/supervisor/tasks", tasks, "state", "completed"),
                ("/api/supervisor/goals", goals, "state", "achieved"),
            )
            for path, items, field, new_value in cases:
                with self.subTest(path=path):
                    status, headers, body = self._get(conn, path)
                    self.assertEqual(status, 200)
                    etag = headers.get("ETag")
                    self.assertRegex(etag or "", ETAG_RE)
                    self.assertEqual(etag, _etag_for(body))

                    status, headers, body = self._get(conn, path, etag=etag)
                    self.assertEqual(status, 304)
                    self.assertEqual(body, b"")
                    self.assertEqual(headers.get("Content-Length"), "0")
                    self.assertEqual(headers.get("ETag"), etag)
                    self.assertEqual(headers.get("Cache-Control"), "no-store")

                    items[0][field] = new_value
                    status, headers, body = self._get(conn, path, etag=etag)
                    self.assertEqual(status, 200)
                    new_etag = headers.get("ETag")
                    self.assertRegex(new_etag or "", ETAG_RE)
                    self.assertEqual(new_etag, _etag_for(body))
                    self.assertNotEqual(new_etag, etag)

                    status, headers, body = self._get(conn, path, etag=new_etag)
                    self.assertEqual(status, 304)
                    self.assertEqual(body, b"")
                    self.assertEqual(headers.get("ETag"), new_etag)

            status, headers, body = self._get(conn, "/api/supervisor/no-such-route")
            self.assertEqual(status, 404)
            self.assertIsNone(headers.get("ETag"))
            self.assertTrue(body)

            self.control.settings.agent_supervisor_enabled = False
            for path, _, _, _ in cases:
                with self.subTest(disabled=path):
                    status, headers, body = self._get(conn, path)
                    self.assertEqual(status, 409)
                    self.assertIsNone(headers.get("ETag"))
                    self.assertEqual(json.loads(body).get("code"), "agent_supervisor_disabled")


class HandlerWithoutHeadersTests(unittest.TestCase):
    def test_poll_json_without_headers_still_writes_the_body(self) -> None:
        handler = web_console.WebConsoleHandler.__new__(web_console.WebConsoleHandler)
        handler.close_connection = False
        handler.request_version = "HTTP/1.1"
        handler.command = "GET"
        handler.path = "/api/jobs"
        handler.requestline = "GET /api/jobs HTTP/1.1"
        handler.client_address = ("127.0.0.1", 9)
        chunks: list[bytes] = []

        class _Writer:
            def write(self, data: bytes) -> int:
                chunks.append(data)
                return len(data)

            def flush(self) -> None:
                return None

        handler.wfile = _Writer()  # type: ignore[assignment]
        handler._json_poll(200, {"jobs": [{"id": "job-0"}]})
        raw = b"".join(chunks)
        self.assertIn(b"200", raw)
        self.assertIn(b'{"jobs":[{"id":"job-0"}]}', raw)
        self.assertIn(b"ETag: ", raw)

        chunks.clear()
        body = b'{"jobs":[{"id":"job-0"}]}'
        handler.headers = {"If-None-Match": _etag_for(body)}  # type: ignore[attr-defined]
        handler._json_poll(200, {"jobs": [{"id": "job-0"}]})
        raw = b"".join(chunks)
        self.assertIn(b"304", raw)
        self.assertIn(b"Content-Length: 0", raw)
        self.assertNotIn(body, raw)


if __name__ == "__main__":
    unittest.main()
