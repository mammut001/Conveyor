"""Every POST route of the desktop agent server: status and body per request."""
from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# The server exits at import when the desktop node is enabled without a token
# (CI's all-feature-flags job); give it one for the import.
with mock.patch.dict(os.environ, {"CONVEYOR_DESKTOP_AGENT_TOKEN": "test-token"}):
    from conveyor.entrypoints import desktop_agent_server
    from conveyor.entrypoints.desktop_agent_server import DesktopAgentHTTPHandler

TOKEN = "test-token"
NODE_ID = "macbook-payton"

UNAUTHORIZED = (401, {"ok": False, "error": "Unauthorized: Invalid or missing token"})
DISABLED = (403, {"ok": False, "error": "Forbidden: Desktop node is disabled."})
BAD_JSON = (400, {"ok": False, "error": "Invalid JSON body"})
WRONG_NODE = (400, {"ok": False, "error": "node_id mismatch", "expected_node_id": NODE_ID})
NOT_FOUND_ENDPOINT = (404, {"ok": False, "error": "Endpoint not found"})
NOT_IMPLEMENTED = (501, {
    "ok": False,
    "error": "not_implemented",
    "message": (
        "External observe request creation is disabled. "
        "Create requests via chat (/observe_request) or internal control-plane API."
    ),
})


class _Writer:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.chunks.append(data)
        return len(data)

    def flush(self) -> None:
        return None


def post(path, body=b"", *, settings, token=TOKEN, content_type="application/json", content_length=None):
    """Run one POST through the handler and return (status, decoded JSON body)."""
    handler = DesktopAgentHTTPHandler.__new__(DesktopAgentHTTPHandler)
    handler.command = "POST"
    handler.path = path
    handler.requestline = f"POST {path} HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    handler.client_address = ("127.0.0.1", 0)
    handler.close_connection = True

    headers = {"Content-Length": str(len(body) if content_length is None else content_length)}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if content_type is not None:
        headers["Content-Type"] = content_type
    handler.headers = headers
    handler.rfile = io.BytesIO(body)
    handler.wfile = _Writer()

    status: dict[str, int] = {}

    def send_response(code, message=None):
        status["code"] = int(code)

    handler.send_response = send_response
    handler.send_header = lambda key, value: None
    handler.end_headers = lambda: None

    with mock.patch.object(desktop_agent_server, "settings", settings):
        handler.do_POST()

    payload = b"".join(handler.wfile.chunks)
    return status.get("code"), (json.loads(payload) if payload else None)


def _observe_result(settings) -> dict:
    screenshot_dir = Path(settings.codex_memory_root) / "desktop" / "screenshots"
    return {
        "screenshot_id": "shot-1",
        "path": str(screenshot_dir / "shot-1.png"),
        "metadata_path": str(screenshot_dir / "shot-1.json"),
        "sha256": "a" * 64,
        "width": 100,
        "height": 50,
        "bytes": 1234,
    }


def _json_routes(settings) -> dict[str, tuple[dict, tuple, tuple]]:
    """path -> (body, expected response, expected response for a wrong node_id)."""
    return {
        "/desktop/register": (
            {
                "node_id": NODE_ID,
                "display_name": "Payton MacBook",
                "agent_version": "0.1.0",
                "host": {"platform": "macOS", "hostname": "Paytons-MacBook", "arch": "arm64"},
            },
            (200, {
                "ok": True,
                "node_id": NODE_ID,
                "status": "online",
                "heartbeat_interval_seconds": 30,
                "capabilities": ["screen.screenshot", "desktop.observe", "computer_use.stub"],
            }),
            WRONG_NODE,
        ),
        "/desktop/heartbeat": (
            {"node_id": NODE_ID, "agent_state": "idle", "last_action": "heartbeat_test"},
            (404, {"ok": False, "error": f"Node {NODE_ID} not registered"}),
            WRONG_NODE,
        ),
        "/desktop/observe/claim": (
            {"node_id": NODE_ID, "request_id": "obs_missing"},
            (409, {"ok": False, "error": "request_not_found"}),
            WRONG_NODE,
        ),
        "/desktop/observe/complete": (
            {"node_id": NODE_ID, "request_id": "obs_missing", "result": _observe_result(settings)},
            (409, {"ok": False, "error": "request_not_found"}),
            WRONG_NODE,
        ),
        "/desktop/observe/fail": (
            {"node_id": NODE_ID, "request_id": "obs_missing", "error": "capture_failed"},
            (409, {"ok": False, "error": "request_not_found"}),
            WRONG_NODE,
        ),
        "/desktop/upload/claim": (
            {"node_id": NODE_ID, "upload_id": "upl_missing"},
            (409, {"ok": False, "error": "request_not_found"}),
            WRONG_NODE,
        ),
        "/desktop/upload/fail": (
            {"node_id": NODE_ID, "upload_id": "upl_missing", "error": "upload_failed"},
            (409, {"ok": False, "error": "request_not_found"}),
            WRONG_NODE,
        ),
        # Creation from outside the control plane stays disabled and ignores node_id.
        "/desktop/observe/request": (
            {"node_id": NODE_ID},
            NOT_IMPLEMENTED,
            NOT_IMPLEMENTED,
        ),
        "/desktop/computer/task/step/claim": (
            {"node_id": NODE_ID, "step_id": "step_missing"},
            (409, {"ok": False, "error": "step_not_found"}),
            WRONG_NODE,
        ),
        "/desktop/computer/task/step/complete": (
            {"node_id": NODE_ID, "step_id": "step_missing", "result": {}},
            (409, {"ok": False, "error": "step_not_found"}),
            WRONG_NODE,
        ),
        "/desktop/computer/task/step/fail": (
            {"node_id": NODE_ID, "step_id": "step_missing", "error": "step_failed"},
            (409, {"ok": False, "error": "step_not_found"}),
            WRONG_NODE,
        ),
    }


def _upload_path(upload_id: str, sha256: str, nbytes: int, node_id: str = NODE_ID) -> str:
    return (
        "/desktop/upload/complete"
        f"?upload_id={upload_id}&node_id={node_id}"
        f"&sha256={sha256}&bytes={nbytes}&width=100&height=100"
    )


PNG_BYTES = b"\x89PNG\r\n\x1a\nthumbnail-body"
PNG_SHA = hashlib.sha256(PNG_BYTES).hexdigest()


class DesktopAgentRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dirs: list[tempfile.TemporaryDirectory] = []
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        for directory in self._dirs:
            directory.cleanup()

    def settings(self, *, enabled: bool = True, upload_enabled: bool = True):
        directory = tempfile.TemporaryDirectory()
        self._dirs.append(directory)
        return dataclasses.replace(
            desktop_agent_server.settings,
            conveyor_desktop_node_enabled=enabled,
            conveyor_desktop_node_id=NODE_ID,
            conveyor_desktop_agent_token=TOKEN,
            conveyor_desktop_upload_enabled=upload_enabled,
            conveyor_desktop_screenshot_dir=None,
            conveyor_desktop_upload_temp_dir=None,
            codex_memory_root=Path(directory.name),
        )

    def _upload_store(self, settings, *, status: str, upload_id: str = "upl_test_1") -> str:
        from conveyor.desktop.desktop_upload_requests import save_upload_requests

        save_upload_requests(settings, {
            upload_id: {
                "upload_id": upload_id,
                "screenshot_id": "shot-1",
                "node_id": NODE_ID,
                "status": status,
                "created_at": "2026-12-23T00:00:00Z",
                "updated_at": "2026-12-23T00:00:00Z",
                "expires_at": "2099-01-01T00:00:00Z",
                "max_width": 1280,
                "max_height": 800,
                "max_bytes": 750000,
                "delivered": False,
                "result": None,
                "error": None,
            },
        })
        return upload_id

    def test_json_routes_reject_bad_requests(self) -> None:
        for path in _json_routes(self.settings()):
            with self.subTest(path=path):
                settings = self.settings()
                body, _valid, _wrong = _json_routes(settings)[path]
                encoded = json.dumps(body).encode()

                self.assertEqual(
                    post(path, encoded, settings=settings, token=None), UNAUTHORIZED
                )
                self.assertEqual(
                    post(path, encoded, settings=self.settings(enabled=False)), DISABLED
                )
                self.assertEqual(
                    post(path, b"{malformed", settings=self.settings()), BAD_JSON
                )

    def test_json_routes_reject_a_wrong_node_id(self) -> None:
        for path in _json_routes(self.settings()):
            with self.subTest(path=path):
                settings = self.settings()
                body, _valid, wrong = _json_routes(settings)[path]
                body = dict(body, node_id="wrong-node")
                self.assertEqual(
                    post(path, json.dumps(body).encode(), settings=settings), wrong
                )

    def test_json_routes_answer_a_valid_or_missing_target(self) -> None:
        for path in _json_routes(self.settings()):
            with self.subTest(path=path):
                settings = self.settings()
                body, valid, _wrong = _json_routes(settings)[path]
                self.assertEqual(
                    post(path, json.dumps(body).encode(), settings=settings), valid
                )

    def test_heartbeat_for_a_registered_node_reports_the_server_time(self) -> None:
        settings = self.settings()
        body = {"node_id": NODE_ID, "agent_state": "idle", "last_action": "heartbeat_test"}
        encoded = json.dumps(body).encode()
        register = {
            "node_id": NODE_ID,
            "display_name": "Payton MacBook",
            "agent_version": "0.1.0",
            "host": {"platform": "macOS"},
        }
        post("/desktop/register", json.dumps(register).encode(), settings=settings)

        status, payload = post("/desktop/heartbeat", encoded, settings=settings)

        self.assertEqual(status, 200)
        self.assertIsInstance(payload.pop("server_time"), int)
        self.assertEqual(payload, {"ok": True, "node_id": NODE_ID, "status": "online"})

    def test_each_route_is_served_by_its_own_method(self) -> None:
        routes = DesktopAgentHTTPHandler._POST_ROUTES
        self.assertEqual(len(set(routes.values())), len(routes))

        settings = self.settings()
        probe = json.dumps({"node_id": NODE_ID}).encode()

        def stub(name):
            def handler(_self, body):
                _self.send_json(418, {"ok": False, "handled_by": name, "body": body})
            return handler

        for path, name in routes.items():
            with self.subTest(path=path), mock.patch.object(
                DesktopAgentHTTPHandler, name, stub(name)
            ):
                self.assertEqual(
                    post(path, probe, settings=settings),
                    (418, {"ok": False, "handled_by": name, "body": {"node_id": NODE_ID}}),
                )

        with mock.patch.object(DesktopAgentHTTPHandler, "_post_upload_complete") as upload:
            post(_upload_path("upl_x", PNG_SHA, len(PNG_BYTES)), PNG_BYTES, settings=settings)
        upload.assert_called_once_with()

    def test_unknown_path_is_not_matched_by_a_route_prefix(self) -> None:
        settings = self.settings()
        body = {"node_id": NODE_ID, "display_name": "Payton MacBook", "agent_version": "0.1.0", "host": {}}
        self.assertEqual(
            post("/desktop/register?x=1", json.dumps(body).encode(), settings=settings),
            NOT_FOUND_ENDPOINT,
        )

    def test_upload_route_rejections(self) -> None:
        settings = self.settings()
        path = _upload_path("upl_test_1", PNG_SHA, len(PNG_BYTES))

        def upload(request_path, *, settings, token=TOKEN, content_length=None):
            return post(
                request_path, PNG_BYTES, settings=settings, token=token,
                content_type="image/png", content_length=content_length,
            )

        self.assertEqual(upload(path, settings=settings, token=None), UNAUTHORIZED)
        self.assertEqual(upload(path, settings=self.settings(enabled=False)), DISABLED)
        self.assertEqual(
            upload(path, settings=self.settings(upload_enabled=False)),
            (403, {"ok": False, "error": "upload_disabled"}),
        )
        self.assertEqual(
            upload("/desktop/upload/complete", settings=settings),
            (400, {"ok": False, "error": "Missing query parameters"}),
        )
        self.assertEqual(
            upload(_upload_path("upl_../x", PNG_SHA, len(PNG_BYTES)), settings=settings),
            (400, {"ok": False, "error": "Invalid upload_id format"}),
        )
        self.assertEqual(
            upload(
                _upload_path("upl_test_1", PNG_SHA, len(PNG_BYTES), node_id="wrong-node"),
                settings=settings,
            ),
            WRONG_NODE,
        )
        self.assertEqual(
            upload(path, settings=settings, content_length=len(PNG_BYTES) + 1),
            (400, {"ok": False, "error": "Content-Length does not match bytes parameter"}),
        )
        self.assertEqual(
            post(path, PNG_BYTES, settings=settings, content_type="text/plain"),
            (400, {"ok": False, "error": "Invalid Content-Type"}),
        )

    def test_upload_route_needs_a_claimed_request(self) -> None:
        settings = self.settings()
        path = _upload_path("upl_test_1", PNG_SHA, len(PNG_BYTES))

        self.assertEqual(
            post(path, PNG_BYTES, settings=settings, content_type="image/png"),
            (404, {"ok": False, "error": "request_not_found"}),
        )

        self._upload_store(settings, status="pending")
        self.assertEqual(
            post(path, PNG_BYTES, settings=settings, content_type="image/png"),
            (409, {"ok": False, "error": "invalid_status", "status": "pending"}),
        )

    def test_upload_route_stores_a_claimed_thumbnail(self) -> None:
        settings = self.settings()
        upload_id = self._upload_store(settings, status="claimed")
        path = _upload_path(upload_id, PNG_SHA, len(PNG_BYTES))

        status, payload = post(path, PNG_BYTES, settings=settings, content_type="image/png")

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["request"]["status"], "completed")
        self.assertEqual(payload["request"]["result"]["source_screenshot_id"], "shot-1")
        stored = Path(settings.codex_memory_root) / "desktop" / "uploads" / f"{upload_id}.png"
        self.assertEqual(stored.read_bytes(), PNG_BYTES)


if __name__ == "__main__":
    unittest.main()
