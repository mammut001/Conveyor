"""Screenshot delivery must send the upload that was asked for, and
/upload_status must not push another channel's thumbnail."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from channel.types import InboundMessage


def _settings(root: Path):
    from conveyor.core.config import Settings

    mem = root / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (root / "ws").mkdir(parents=True, exist_ok=True)
    (root / "tasks").mkdir(parents=True, exist_ok=True)
    return Settings(
        telegram_bot_token="test-token",
        telegram_allowed_user_id=1,
        codex_workspace_root=root / "ws",
        codex_bin="codex",
        codex_task_root=root / "tasks",
        codex_model=None,
        codex_timeout_seconds=30,
        telegram_progress_seconds=1,
        codex_retry_429_delays_seconds=(),
        codex_memory_root=mem,
        user_timezone="UTC",
        conveyor_desktop_upload_enabled=True,
        conveyor_desktop_node_enabled=False,
    )


def _upload(upload_id: str, *, channel: str, chat_id: str, path: str, observe_id: str, created_at: str) -> dict:
    return {
        "upload_id": upload_id,
        "observe_request_id": observe_id,
        "screenshot_id": observe_id,
        "node_id": "mac",
        "status": "completed",
        "kind": "thumbnail",
        "created_at": created_at,
        "updated_at": created_at,
        "created_by_channel": channel,
        "created_by_chat_id": chat_id,
        "created_by_operator_id": "op",
        "delivered": False,
        "result": {
            "upload_id": upload_id,
            "thumbnail_path": path,
            "sha256": "abc",
            "bytes": 3,
            "width": 1,
            "height": 1,
        },
    }


class _Port:
    def __init__(self, own_chat: str) -> None:
        self.own_chat = own_chat
        self.sent: list[tuple[str, str]] = []

    async def send_image(self, *, chat_id: str, image_path: str, caption: str) -> None:
        if chat_id != self.own_chat:
            raise RuntimeError(f"wrong chat {chat_id}")
        self.sent.append((chat_id, image_path))


class UploadDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings = _settings(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_screenshot_request_delivers_the_upload_it_asked_for(self) -> None:
        from conveyor.desktop.desktop_upload_requests import load_upload_requests, save_upload_requests
        from handlers.tools.observe_tools import exec_desktop_observe_request

        old_path = self.root / "old.png"
        asked_path = self.root / "asked.png"
        newer_path = self.root / "newer.png"
        for path, body in ((old_path, b"old"), (asked_path, b"new"), (newer_path, b"top")):
            path.write_bytes(body)
        chat = "chat-1"
        save_upload_requests(self.settings, {
            "upl_a_old": _upload(
                "upl_a_old", channel="telegram", chat_id=chat, path=str(old_path),
                observe_id="obs_old", created_at="2020-01-01T00:00:00Z",
            ),
            "upl_b_asked": _upload(
                "upl_b_asked", channel="telegram", chat_id=chat, path=str(asked_path),
                observe_id="obs_asked", created_at="2020-01-02T00:00:00Z",
            ),
            "upl_c_newer": _upload(
                "upl_c_newer", channel="telegram", chat_id=chat, path=str(newer_path),
                observe_id="obs_newer", created_at="2020-01-03T00:00:00Z",
            ),
        })
        observe = {
            "request_id": "obs_asked",
            "status": "completed",
            "auto_upload_thumbnail": True,
            "node_id": "mac",
        }
        msg = InboundMessage(
            channel="telegram", operator_id="op", chat_id=chat,
            message_id="m1", text="截图", chat_type="p2p",
        )
        port = _Port(chat)

        def _create(*_args, **_kwargs):
            return {"ok": True, "request": observe}

        def _get_observe(_settings, _req_id):
            return observe

        def _ensure(*_args, **_kwargs):
            return {"ok": True, "request": {"upload_id": "upl_b_asked"}}

        def _get_upload(_settings, upload_id):
            return load_upload_requests(_settings).get(upload_id)

        with patch("conveyor.desktop.desktop_observe_requests.create_observe_request", _create), \
             patch("conveyor.desktop.desktop_observe_requests.get_observe_request", _get_observe), \
             patch("conveyor.desktop.desktop_upload_requests.ensure_upload_request_for_observe", _ensure), \
             patch("conveyor.desktop.desktop_upload_requests.get_upload_request", _get_upload):
            text = asyncio.run(exec_desktop_observe_request(
                self.settings, msg, "截图", port=port,
            ))

        self.assertIn("缩略图已发送", text)
        self.assertEqual(port.sent, [(chat, str(asked_path))])
        stored = load_upload_requests(self.settings)
        self.assertTrue(stored["upl_b_asked"].get("delivered"))
        self.assertFalse(stored["upl_a_old"].get("delivered"))
        self.assertFalse(stored["upl_a_old"].get("delivery_failed"))
        self.assertFalse(stored["upl_c_newer"].get("delivered"))
        self.assertFalse(stored["upl_c_newer"].get("delivery_failed"))

    def test_upload_status_does_not_send_another_channels_thumbnail(self) -> None:
        from conveyor.desktop.desktop_upload_requests import load_upload_requests, save_upload_requests
        from handlers.tools.upload_tools import exec_desktop_upload_status

        feishu_path = self.root / "feishu.png"
        other_path = self.root / "other.png"
        own_path = self.root / "own.png"
        for path in (feishu_path, other_path, own_path):
            path.write_bytes(b"png")
        save_upload_requests(self.settings, {
            "upl_feishu": _upload(
                "upl_feishu", channel="feishu", chat_id="oc_feishu", path=str(feishu_path),
                observe_id="obs_feishu", created_at="2020-01-01T00:00:00Z",
            ),
            "upl_other_chat": _upload(
                "upl_other_chat", channel="telegram", chat_id="other-chat", path=str(other_path),
                observe_id="obs_other", created_at="2020-01-02T00:00:00Z",
            ),
            "upl_own": _upload(
                "upl_own", channel="telegram", chat_id="tg-chat", path=str(own_path),
                observe_id="obs_own", created_at="2020-01-03T00:00:00Z",
            ),
        })
        msg = InboundMessage(
            channel="telegram", operator_id="op", chat_id="tg-chat",
            message_id="m1", text="/upload_status", chat_type="p2p",
        )
        port = _Port("tg-chat")
        text = asyncio.run(exec_desktop_upload_status(
            self.settings, "", port=port, msg=msg,
        ))
        self.assertEqual(port.sent, [("tg-chat", str(own_path))])
        for upload_id in ("upl_feishu", "upl_other_chat", "upl_own"):
            self.assertIn(upload_id, text)
        stored = load_upload_requests(self.settings)
        self.assertTrue(stored["upl_own"].get("delivered"))
        for upload_id in ("upl_feishu", "upl_other_chat"):
            self.assertFalse(stored[upload_id].get("delivered"))
            self.assertFalse(stored[upload_id].get("delivery_failed"))


if __name__ == "__main__":
    unittest.main()
