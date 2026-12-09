from __future__ import annotations

import asyncio
import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from conveyor.entrypoints.web_console import WebConsoleHandler, WebConsoleServer


TOKEN = "test-token-0123456789-abcdefghijklmnopqrstuvwxyz"


class FakeJob:
    id = "q2"


class FakeControl:
    runner = object()

    def system_status(self):
        return {"uptime_seconds": 1, "queue": {"depth": 0}}

    def provider_config(self):
        return {"provider_id": "minimax", "model": "MiniMax-M3", "api_key_configured": True, "api_key_hint": "••••1234"}

    def update_provider_config(self, payload):
        return {**payload, "api_key": None, "api_key_configured": True, "api_key_hint": "••••5678"}

    def activate_provider_config(self, payload):
        if payload.get("provider_id") != "deepseek":
            raise ValueError("没有找到这个服务商")
        return {"provider_id": "deepseek", "model": payload.get("model") or "deepseek-chat",
                "saved_providers": [{"provider_id": "deepseek", "active": True}]}

    def list_sessions(self):
        return [{"id": "web-a", "title": "Session"}]

    def get_session(self, session_id, **_kwargs):
        return {"id": session_id, "jobs": []} if session_id == "web-a" else None

    def archive_session(self, session_id):
        return session_id == "web-a"

    def delete_session(self, session_id):
        return session_id == "web-a"

    def resolve_session_identity(self, session_id):
        return ("web", "web-console", "web-a") if session_id == "web-a" else None

    def list_jobs(self, _limit=100):
        return [{"id": "q1", "state": "running", "chat_id": "web-a"}]

    def get_job(self, job_id):
        return {"id": job_id, "state": "running"} if job_id == "q1" else None

    def events(self, job_id, after=0, limit=500):
        if job_id == "q1" and after < 1:
            return [{"schema_version": 1, "event_id": "event-1", "sequence": 1,
                     "timestamp": "2026-01-01T00:00:00Z", "kind": "task.started",
                     "job_id": "q1", "payload": {}}]
        return []

    async def diff(self, job_id):
        return {"job_id": job_id, "diff": "@@ test"} if job_id == "q1" else None

    def list_approvals(self):
        return [{"id": "approval-1", "job_id": "q1", "status": "pending"}]

    def request_approval(self, job_id, action):
        if job_id != "q1":
            raise KeyError(job_id)
        return {"id": "approval-1", "job_id": job_id, "action": action, "status": "pending"}

    async def decide_approval(self, approval_id, approve):
        return {"id": approval_id, "status": "accepted" if approve else "rejected"}

    async def cancel_job(self, job_id):
        return (job_id == "q1", "cancelled")

    async def emergency_stop(self):
        return "stopped"

    def nodes(self):
        return [{"id": "vps", "status": "online"}]

    def computer_status(self):
        return {"armed": False, "arm_remaining_seconds": 0, "active_task": None, "screenshots": []}

    def request_host_screen(self):
        return {"ok": True, "request": {"request_id": "obs_test", "status": "pending"}}

    def artifact_path(self, _artifact_id):
        return None


async def fake_submit(*_args, **_kwargs):
    return True, "queued", FakeJob()


class WebApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loop = asyncio.new_event_loop()
        cls.loop_thread = threading.Thread(target=cls.loop.run_forever, daemon=True)
        cls.loop_thread.start()
        cls.server = WebConsoleServer(
            ("127.0.0.1", 0), WebConsoleHandler,
            control=FakeControl(), loop=cls.loop, token=TOKEN,
        )
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close()
        cls.loop.call_soon_threadsafe(cls.loop.stop)
        cls.loop_thread.join(timeout=2); cls.server_thread.join(timeout=2)

    def request(self, method, path, body=None, authorized=True):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["Authorization"] = f"Bearer {TOKEN}"
        data = json.dumps(body).encode() if body is not None else None
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        payload = json.loads(response.read() or b"{}")
        connection.close()
        return response.status, payload

    def test_health_and_unauthorized_rejection(self):
        status, body = self.request("GET", "/api/health", authorized=False)
        self.assertEqual(status, 200); self.assertTrue(body["ok"])
        status, _ = self.request("GET", "/api/jobs", authorized=False)
        self.assertEqual(status, 401)

    def test_encoded_or_doubled_api_paths_still_need_the_token(self):
        # Routing matches decoded segments; the auth gate must as well.
        for path in ("/%61pi/jobs/q1", "/%61pi/jobs/q1/diff", "/%61pi/jobs/q1/events",
                     "//api/jobs/q1", "/%41PI/jobs/q1"):
            with self.subTest(path=path):
                status, body = self.request("GET", path, authorized=False)
                self.assertIn(status, (401, 404), body)
                self.assertNotIn("diff", body)
                self.assertNotIn("prompt", json.dumps(body))
        status, _ = self.request("GET", "/%61pi/jobs/q1", authorized=True)
        self.assertEqual(status, 200)
        # An encoded slash never matches an API route (it falls through to the
        # static app shell); it must not return job data either.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("GET", "/api%2Fjobs/q1")
        raw = connection.getresponse().read().decode("utf-8", "replace")
        connection.close()
        self.assertNotIn("q1", raw)

    def test_sessions_jobs_event_replay_and_diff(self):
        self.assertEqual(self.request("GET", "/api/sessions")[0], 200)
        self.assertEqual(self.request("DELETE", "/api/sessions/web-a")[0], 200)
        self.assertEqual(self.request("DELETE", "/api/sessions/unknown")[0], 404)
        status, jobs = self.request("GET", "/api/jobs")
        self.assertEqual(status, 200); self.assertEqual(jobs["jobs"][0]["id"], "q1")
        status, events = self.request("GET", "/api/jobs/q1/events?after=0")
        self.assertEqual(status, 200); self.assertEqual(events["events"][0]["sequence"], 1)
        status, replay = self.request("GET", "/api/jobs/q1/events?after=1")
        self.assertEqual(status, 200); self.assertEqual(replay["events"], [])
        self.assertEqual(self.request("GET", "/api/jobs/q1/diff")[0], 200)

    def test_provider_config_is_authenticated_and_never_echoes_key(self):
        # The POST saves the key to $CONVEYOR_ENV_FILE (default ./.env, the repo
        # checkout) and os.environ: keep both inside this test.
        tmp = tempfile.TemporaryDirectory(prefix="web-api-provider-")
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"CONVEYOR_ENV_FILE": os.path.join(tmp.name, "provider.env")})
        env.start()
        self.addCleanup(env.stop)
        status, config = self.request("GET", "/api/config/provider")
        self.assertEqual(status, 200); self.assertTrue(config["api_key_configured"])
        self.assertEqual(self.request("GET", "/api/config/provider", authorized=False)[0], 401)
        status, result = self.request("POST", "/api/config/provider", {
            "provider_id": "deepseek", "model": "deepseek-chat", "api_key": "sk-secret-value",
        })
        self.assertEqual(status, 200)
        self.assertNotIn("sk-secret-value", json.dumps(result))

    def test_provider_activate_returns_config_or_400(self):
        status, result = self.request("POST", "/api/config/provider/activate", {"provider_id": "deepseek"})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(result["config"]["model"], "deepseek-chat")
        status, result = self.request("POST", "/api/config/provider/activate", {"provider_id": "deepseek", "model": "deepseek-reasoner"})
        self.assertEqual(status, 200)
        self.assertEqual(result["config"]["model"], "deepseek-reasoner")
        status, result = self.request("POST", "/api/config/provider/activate", {"provider_id": "missing"})
        self.assertEqual(status, 400)
        self.assertEqual(result["error"], "没有找到这个服务商")
        self.assertEqual(self.request("POST", "/api/config/provider/activate", {"provider_id": "deepseek"}, authorized=False)[0], 401)

    def test_realtime_connect_event_and_reconnect_cursor(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.request("GET", "/api/events/stream?job_id=q1&after=0", headers={"Authorization": f"Bearer {TOKEN}"})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        lines = [response.readline().decode("utf-8") for _ in range(4)]
        self.assertTrue(any("event-1" in line for line in lines))
        connection.close()
        status, replay = self.request("GET", "/api/jobs/q1/events?after=1")
        self.assertEqual(status, 200); self.assertEqual(replay["events"], [])

    def test_task_cancel_and_authorized_mutations(self):
        with patch("conveyor.entrypoints.web_console.submit_codex_job", fake_submit):
            status, task = self.request("POST", "/api/tasks", {"prompt": "hello", "session_id": "web-a", "execution_only": True})
        self.assertEqual(status, 202); self.assertEqual(task["job_id"], "q2")
        self.assertEqual(self.request("POST", "/api/jobs/q1/cancel", {})[0], 200)
        self.assertEqual(self.request("POST", "/api/jobs/q1/cancel", {}, authorized=False)[0], 401)

    def test_apply_discard_require_scoped_approval(self):
        status, result = self.request("POST", "/api/jobs/q1/apply", {})
        self.assertEqual(status, 202); self.assertEqual(result["approval"]["status"], "pending")
        status, result = self.request("POST", "/api/approvals/approval-1/approve", {})
        self.assertEqual(status, 200); self.assertEqual(result["status"], "accepted")
        status, result = self.request("POST", "/api/approvals/approval-1/reject", {})
        self.assertEqual(status, 200); self.assertEqual(result["status"], "rejected")

    def test_nodes_computer_and_emergency_stop(self):
        self.assertEqual(self.request("GET", "/api/nodes")[0], 200)
        self.assertEqual(self.request("GET", "/api/computer/status")[0], 200)
        status, result = self.request("POST", "/api/computer/screenshot", {}, authorized=False)
        self.assertEqual(status, 401)
        status, result = self.request("POST", "/api/computer/screenshot", {})
        self.assertEqual(status, 202); self.assertEqual(result["request"]["request_id"], "obs_test")
        self.assertEqual(self.request("POST", "/api/computer/stop", {})[0], 200)

    def test_web_task_fix_mode_and_fast_command(self):
        # Fix mode directly submits Codex job
        with patch("conveyor.entrypoints.web_console.submit_codex_job", fake_submit):
            status, task = self.request("POST", "/api/tasks", {
                "prompt": "fix a typo", "mode": "fix", "session_id": "web-a"
            })
            self.assertEqual(status, 202)
            self.assertEqual(task["job_id"], "q2")

        # Fast command (/help) executes through dispatch and returns ok without a job_id
        status, res = self.request("POST", "/api/tasks", {
            "prompt": "/help", "mode": "run", "session_id": "web-a"
        })
        self.assertEqual(status, 202)
        self.assertIsNone(res["job_id"])
        self.assertEqual(res["message"], "ok")


if __name__ == "__main__":
    unittest.main()
