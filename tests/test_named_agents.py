"""P3-2 opt-in per-agent tool, memory, routine and transcript regressions."""
from __future__ import annotations

import asyncio
import multiprocessing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from channel.types import InboundMessage
from handlers.tools.confirm import create_pending, get_pending
from handlers.tools.runner import execute_confirmed
from conveyor.browser import egress_taint

from conveyor.agents.agents import AgentStore, chat_id_for, session_id_for, instructions_for_chat
from handlers.chat_tools import build_tool_schemas
from handlers.tools.runner import run_tool
from personal_tools.long_term_memory import owner_for_chat, memory_remember, memory_search
from personal_tools.routines import routine_list, routine_pause
from conveyor.core.transcript_store import get_transcript_store
from conveyor.agents import named_agents
from conveyor.automation import routines


def settings_for(root):
    from conveyor.core.config import Settings
    return replace(Settings(
        telegram_bot_token="test-token",
        telegram_allowed_user_id=1,
        codex_workspace_root=root,
        codex_bin="codex",
        codex_task_root=root / "tasks",
        codex_model=None,
        codex_timeout_seconds=30,
        codex_retry_429_delays_seconds=(),
        telegram_progress_seconds=1,
        codex_memory_root=root,
        user_timezone="UTC",
        agents_enabled=True,
    ), long_term_memory_enabled=True, routines_enabled=True)


def _create_legacy_agent_db(path):
    """Create the old agents table in a fresh interpreter.

    This process imports sqlite3. Opening a connection here and then forking
    makes macOS system Python 3.9 segfault inside SQLite (exit -11), so the
    children never report. The race under test is the four children.
    """
    script = (
        "import sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1])\n"
        "conn.execute('CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT)')\n"
        "conn.execute(\"INSERT INTO agents(id, name) VALUES('default', 'Conveyor')\")\n"
        "conn.commit()\n"
        "conn.close()\n"
    )
    subprocess.check_call([sys.executable, "-c", script, str(path)])


def _migrate_old_agent_db(path, start, queue):
    try:
        if not start.wait(10):
            raise RuntimeError("migration start timed out")
        named_agents.ensure_schema(path)
        queue.put(("ok", ""))
    except BaseException as exc:
        queue.put(("error", f"{type(exc).__name__}: {exc}"))


def _race_migration_subprocesses(db):
    """Four fresh interpreters migrate one database.

    Forking this process after it has opened SQLite segfaults on macOS
    system Python 3.9. A new interpreter still races the same ALTER.
    """
    script = (
        "import sys\n"
        "from conveyor.agents import named_agents\n"
        "named_agents.ensure_schema(sys.argv[1])\n"
    )
    env = os.environ.copy()
    repo = str(Path(__file__).resolve().parents[1])
    previous = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(part for part in (repo, previous) if part)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(db)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for _ in range(4)
    ]
    finished = []
    try:
        for proc in procs:
            try:
                out, err = proc.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
                finished.append((None, out, err))
                continue
            finished.append((proc.returncode, out, err))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
    failed = [item for item in finished if item[0] != 0]
    if failed:
        details = []
        for code, out, err in failed:
            details.append(
                f"exit {code} stdout={out.decode(errors='replace')[-400:]} "
                f"stderr={err.decode(errors='replace')[-400:]}"
            )
        raise AssertionError("; ".join(details))


class MigrationRaceTests(unittest.TestCase):
    def test_four_processes_migrate_old_schema_without_duplicate_columns(self):
        use_subprocess = sys.platform == "darwin"
        if not use_subprocess and "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("POSIX fork required by Linux migration regression")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for iteration in range(4):
                db = root / f"old-{iteration}.sqlite3"
                _create_legacy_agent_db(db)
                if use_subprocess:
                    _race_migration_subprocesses(db)
                else:
                    ctx = multiprocessing.get_context("fork")
                    start, queue = ctx.Event(), ctx.Queue()
                    children = [ctx.Process(target=_migrate_old_agent_db,
                                            args=(str(db), start, queue)) for _ in range(4)]
                    try:
                        for child in children:
                            child.start()
                        start.set()
                        results = [queue.get(timeout=15) for _ in children]
                        for child in children:
                            child.join(timeout=10)
                        self.assertTrue(all(x == ("ok", "") for x in results), results)
                        self.assertTrue(all(child.exitcode == 0 for child in children))
                    finally:
                        for child in children:
                            if child.is_alive():
                                child.terminate()
                                child.join(timeout=5)
                        queue.close()
                with sqlite3.connect(db) as conn:
                    columns = {r[1] for r in conn.execute("PRAGMA table_info(agents)")}
                    self.assertTrue({"persona", "memory_scope", "tools_allowlist"} <= columns)
                    default = conn.execute("SELECT memory_scope FROM agents WHERE id='default'").fetchone()
                    self.assertEqual(default[0], "operator")


class NamedAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # These are the legacy transcript-path tests; Messaging V2 has
        # separate flag-on coverage in test_agent_messaging_v2.py.
        self.env = patch.dict(os.environ, {"CONVEYOR_NAMED_AGENTS": "1",
                                            "CONVEYOR_AGENT_MAILBOX": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.settings = settings_for(Path(self.temp.name))
        self.store = AgentStore(self.settings)
        self.a = self.store.create({"name": "Alpha", "persona": "Research analyst.",
                                    "tools_allowlist": ["notes.search", "agent.message",
                                                        "memory.remember", "memory.search",
                                                        "routine.list", "routine.pause"]})
        self.b = self.store.create({"name": "Beta", "persona": "Quality reviewer.",
                                    "tools_allowlist": ["notes.search", "memory.search",
                                                        "routine.list"]})
        self.a_chat = chat_id_for(self.a["id"])
        self.b_chat = chat_id_for(self.b["id"])

    async def test_schema_is_scoped_and_dispatch_is_fail_closed(self):
        exposed = lambda chat: {s["function"]["name"] for s in build_tool_schemas(
            self.settings, channel="web", chat_id=chat, operator_id="web-console")}
        alpha, beta = exposed(self.a_chat), exposed(self.b_chat)
        self.assertIn("agent__message", alpha)
        self.assertNotIn("agent__message", beta)
        self.assertIn("notes__search", alpha & beta)
        self.assertNotIn("notes__add", alpha | beta)
        self.assertFalse(named_agents.tool_allowed(
            self.settings, "web", self.b_chat, "agent.message"))
        self.assertEqual(await run_tool(self.settings, "notes.add", "secret",
                                        channel="web", chat_id=self.a_chat), "agent tool denied")
        self.assertEqual(await run_tool(self.settings, "agent.message", "{}",
                                        channel="web", chat_id=self.b_chat), "agent tool denied")
        self.store.archive(self.b["id"])
        self.assertNotIn("notes__search", exposed(self.b_chat))

    async def test_default_agent_legacy_tool_inventory_flag_on_off(self):
        for channel, chat_id in (("telegram", "12345"),
                                 ("feishu", "ou_12345"),
                                 ("web", "web-console"),
                                 ("web", "legacy-chat")):
            with self.subTest(channel=channel, chat_id=chat_id):
                identity = "web-console" if channel == "web" else "owner"
                with patch.dict(os.environ, {"CONVEYOR_NAMED_AGENTS": "0"}):
                    baseline = build_tool_schemas(
                        self.settings, channel=channel, chat_id=chat_id,
                        operator_id=identity)
                active = build_tool_schemas(
                    self.settings, channel=channel, chat_id=chat_id,
                    operator_id=identity)
                self.assertEqual(active, baseline)
                self.assertGreater(len(active), 0)
                self.assertTrue(named_agents.tool_allowed(
                    self.settings, channel, chat_id, "notes.search",
                    operator_id=identity))
                result = await run_tool(
                    self.settings, "notes.search", "no matching note",
                    operator_id=identity, channel=channel, chat_id=chat_id)
                self.assertNotEqual(result, "agent tool denied")
        self.assertFalse(named_agents.tool_allowed(
            self.settings, "telegram", "12345", "agent.message"))

    async def test_execute_confirmed_rejects_revoked_allowlist(self):
        class Port:
            def __init__(self):
                self.replies = []

            async def reply(self, _msg, text):
                self.replies.append(text)
                return "ok"

        msg = InboundMessage(
            channel="web", chat_id=self.a_chat,
            operator_id="web-console", message_id="confirm-test", text="yes")
        # An approval must not bypass a new or changed tool restriction.
        pending = create_pending("notes.add", "should never run",
                                 "web-console", self.a_chat, "web")
        port = Port()
        with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock) as call:
            self.assertTrue(await execute_confirmed(
                msg, port, self.settings, pending.token))
            call.assert_not_awaited()
        self.assertIsNone(get_pending(pending.token))
        self.assertIn("agent tool denied", port.replies)

    async def test_revoked_allowlist_cancels_the_shared_relay_row(self):
        from dataclasses import replace
        from conveyor.channels import approval_relay
        from handlers.tools.confirm import clear_all_pending

        settings = replace(
            self.settings,
            approval_relay_enabled=True,
            approval_inbox_enabled=True,
            approval_relay_db=Path(self.temp.name) / "relay.db",
        )
        approval_relay.set_notifier_factory(lambda _channel, _settings: None)
        try:
            msg = InboundMessage(
                channel="web", chat_id=self.a_chat,
                operator_id="web-console", message_id="relay-deny", text="yes")
            pending = create_pending(
                "notes.add", "should never run", "web-console", self.a_chat, "web")
            self.assertTrue(approval_relay.publish(
                settings, pending, summary="Add note", danger="write", source="chat"))

            class Port:
                def __init__(self):
                    self.replies = []

                async def reply(self, _msg, text):
                    self.replies.append(text)
                    return "ok"

            port = Port()
            with patch("handlers.tools.runner.run_tool", new_callable=AsyncMock) as call:
                self.assertTrue(await execute_confirmed(
                    msg, port, settings, pending.token))
                call.assert_not_awaited()
            row = approval_relay.get_relay_row(settings, pending.token)
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "cancelled")
            self.assertIn("agent tool denied", port.replies)

            pending_err = create_pending(
                "notes.add", "relay blows up", "web-console", self.a_chat, "web")
            approval_relay.publish(
                settings, pending_err, summary="Add note", danger="write", source="chat")
            with patch(
                "conveyor.channels.approval_relay.mark_local",
                side_effect=RuntimeError("relay down"),
            ):
                self.assertTrue(await execute_confirmed(
                    msg, port, settings, pending_err.token))
            self.assertIsNone(get_pending(pending_err.token))
            self.assertEqual(port.replies[-1], "agent tool denied")
        finally:
            approval_relay.reset_notifier_factory()
            clear_all_pending()

    async def test_agent_message_respects_private_egress_taint(self):
        import json
        arg = json.dumps({"to": self.b["id"], "text": "Sensitive facts should not leak"})
        with patch("conveyor.browser.egress_taint.enabled", return_value=True):
            egress_taint.mark_read(
                self.settings, "notes.search", operator_id="web-console",
                channel="web", chat_id=self.a_chat)
            self.assertTrue(egress_taint.requires_approval(
                self.settings, "agent.message", operator_id="web-console",
                channel="web", chat_id=self.a_chat))
            denied = await run_tool(
                self.settings, "agent.message", arg, operator_id="web-console",
                channel="web", chat_id=self.a_chat)
            self.assertIn("Outbound blocked", denied)
            self.assertEqual(get_transcript_store(self.settings).messages(
                session_id_for(self.b["id"])), [])
            accepted = await run_tool(
                self.settings, "agent.message", arg, operator_id="web-console",
                channel="web", chat_id=self.a_chat, egress_approved=True)
            self.assertEqual(accepted, "agent message recorded")

    async def test_memory_and_routines_are_agent_isolated(self):
        from personal_tools.long_term_memory import memory_search
        own_a = owner_for_chat(self.settings, "web-console", "web", self.a_chat)
        own_b = owner_for_chat(self.settings, "web-console", "web", self.b_chat)
        self.assertNotEqual(own_a, own_b)
        self.assertEqual(self.a["memory_scope"], "private")
        await memory_remember(self.settings, "The marmalade planet is lavender",
                              operator_id="web-console", channel="web", chat_id=self.a_chat)
        other = await memory_search(self.settings, "marmalade planet",
                                    operator_id="web-console", channel="web", chat_id=self.b_chat)
        self.assertNotIn("lavender", other.text)
        own = await memory_search(self.settings, "marmalade planet",
                                  operator_id="web-console", channel="web", chat_id=self.a_chat)
        self.assertIn("lavender", own.text)

        ra = routines.create_routine(self.settings, "alpha check", "0 8 * * *",
                                     "Check service A", origin_channel="web",
                                     origin_chat_id=self.a_chat)
        rb = routines.create_routine(self.settings, "beta check", "0 9 * * *",
                                     "Check service B", origin_channel="web",
                                     origin_chat_id=self.b_chat)
        a_list = await routine_list(self.settings, operator_id="web-console",
                                    channel="web", chat_id=self.a_chat)
        b_list = await routine_list(self.settings, operator_id="web-console",
                                    channel="web", chat_id=self.b_chat)
        self.assertIn("alpha check", a_list.text)
        self.assertNotIn("beta check", a_list.text)
        self.assertIn("beta check", b_list.text)
        denied = await routine_pause(self.settings, str(rb["id"]),
                                     operator_id="web-console", channel="web",
                                     chat_id=self.a_chat)
        self.assertFalse(denied.ok)
        self.assertTrue(routines.get_routine(self.settings, rb["id"])["enabled"])

    async def test_messages_are_recorded_in_unified_transcript(self):
        import json
        msg = json.dumps({"to": self.b["id"], "text": "Review the isolation fix."})
        response = named_agents.send_message(self.settings, msg,
                                             channel="web", chat_id=self.a_chat,
                                             operator_id="web-console")
        self.assertEqual(response, "agent message recorded")
        store = get_transcript_store(self.settings)
        incoming = store.messages(session_id_for(self.b["id"]))
        outgoing = store.messages(session_id_for(self.a["id"]))
        self.assertEqual(len(incoming), 1)
        self.assertEqual(incoming[0]["kind"], "agent_message")
        self.assertEqual(incoming[0]["role"], "tool")
        self.assertIn("Review the isolation fix.", incoming[0]["content"])
        self.assertEqual(outgoing[0]["kind"], "agent_message")
        self.assertEqual(incoming[0]["metadata"]["from_agent"], self.a["id"])

    async def test_validation_and_default_off_compatibility(self):
        with self.assertRaises(ValueError):
            self.store.update(self.a["id"], {"memory_scope": "operator"})
        with self.assertRaises(ValueError):
            self.store.update(self.a["id"], {"tools_allowlist": ["*"]})
        self.assertEqual(instructions_for_chat(
            self.settings, "web", self.a_chat)[1], "Research analyst.")
        with patch.dict(os.environ, {"CONVEYOR_NAMED_AGENTS": "0"}):
            self.assertTrue(named_agents.tool_allowed(
                self.settings, "web", self.a_chat, "notes.add"))
            self.assertEqual(named_agents.send_message(self.settings, "{}",
                                                       channel="web", chat_id=self.a_chat),
                             "unknown tool")
            self.assertNotIn("agent__message", {s["function"]["name"] for s in
                build_tool_schemas(self.settings, channel="web", chat_id=self.a_chat)})
            self.assertNotIn("tools_allowlist", AgentStore(self.settings).get(self.a["id"]))
