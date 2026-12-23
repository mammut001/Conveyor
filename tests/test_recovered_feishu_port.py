"""Recovered Feishu jobs must reach the live channel without re-running the bot.

`conveyor.entrypoints.feishu_bot` runs as ``__main__`` under systemd, so any
``from conveyor.entrypoints.feishu_bot import ...`` executed the entrypoint a
second time: its channel holder was empty and it reconfigured the shared job
queue with a second runner.
"""
from __future__ import annotations

import ast
import asyncio
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from channel import feishu_live  # noqa: E402
from channel.types import InboundMessage  # noqa: E402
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
        self.assertIsNone(asyncio.run(port.send_new(_MSG, "任务已完成")))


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
