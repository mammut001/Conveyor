"""Archive hides a conversation. The transcript and the root stay."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from channel.types import InboundMessage
from conveyor.agents import agent_conversations as conversations
from conveyor.agents.agents import WEB_OPERATOR, AgentStore, chat_id_for
from conveyor.core.config import Settings
from conveyor.core.transcript_store import get_transcript_store
from agent_coordination import agent_channel_routing as routing
from handlers.job_queue import JobQueue
from handlers.tools.confirm import clear_all_pending, create_pending


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.settings = Settings(
            telegram_bot_token='test', telegram_allowed_user_id=1,
            lark_allowed_open_id='owner', codex_workspace_root=root, codex_bin='codex',
            codex_task_root=root / 'tasks', codex_model=None, codex_timeout_seconds=30,
            codex_retry_429_delays_seconds=(), telegram_progress_seconds=1,
            codex_memory_root=root, user_timezone='UTC', agents_enabled=True,
            chat_mode='auto', chat_api_key='test', chat_model='test')
        flags = patch.dict(os.environ, {
            'CONVEYOR_NAMED_AGENTS': '1',
            'CONVEYOR_AGENT_CONTEXT': '1',
            'CONVEYOR_AGENT_CHANNEL_ROUTING': '1',
        })
        flags.start()
        self.addCleanup(flags.stop)
        clear_all_pending()
        self.addCleanup(clear_all_pending)
        store = AgentStore(self.settings)
        self.agent = store.create({'name': 'Writer', 'tools_allowlist': []})
        self.tg = self.msg('telegram')
        self.fs = self.msg('feishu')
        routing.bind(self.settings, self.tg, 'Writer')
        routing.bind(self.settings, self.fs, 'Writer')

    def msg(self, channel):
        return InboundMessage(
            channel=channel,
            operator_id='1' if channel == 'telegram' else 'owner',
            chat_id='private-' + channel, message_id='m', text='hello', chat_type='p2p')

    def web(self):
        return InboundMessage(
            channel='web', operator_id=WEB_OPERATOR, chat_id=chat_id_for(self.agent['id']),
            message_id=None, text='', chat_type='p2p')

    def listed(self, msg):
        return conversations.list_for_entry(self.settings, msg)

    def test_archive_hides_the_row_keeps_the_transcript_and_returns_to_the_root(self):
        topic = conversations.new(self.settings, self.tg, '账单')
        conversations.select(self.settings, self.fs, topic['id'][:12])
        sid = conversations.transcript_id(topic)
        get_transcript_store(self.settings).append(sid, 'assistant', '账单对过了', kind='chat')
        self.assertEqual(
            conversations.current(
                self.settings, 'telegram', self.tg.chat_id, self.tg.operator_id, self.agent['id'])['id'],
            topic['id'])

        result = conversations.archive(self.settings, self.agent['id'], [topic['id'], topic['id']])
        self.assertEqual(result['archived'], [topic['id']])
        self.assertEqual(result['skipped'], [])
        self.assertNotIn(topic['id'], [row['id'] for row in self.listed(self.tg)])

        again = conversations.archive(self.settings, self.agent['id'], [topic['id'], 'missing'])
        self.assertEqual(again['archived'], [])
        self.assertEqual(
            again['skipped'],
            [{'id': topic['id'], 'reason': 'not_found'}, {'id': 'missing', 'reason': 'not_found'}])

        for msg in (self.tg, self.fs):
            current = conversations.current(
                self.settings, msg.channel, msg.chat_id, msg.operator_id, self.agent['id'])
            self.assertTrue(conversations.is_root(current))
            self.assertEqual(current['origin_channel'], msg.channel)
        summary = conversations.summary(self.settings, self.tg)
        self.assertTrue(conversations.is_root(summary))
        self.assertEqual(get_transcript_store(self.settings).last_message(sid)['content'], '账单对过了')

        path = Path(self.settings.codex_memory_root) / 'state' / 'job_queue.sqlite3'
        db = sqlite3.connect(path)
        stamp = db.execute('SELECT archived_at FROM agent_conversations WHERE id=?', (topic['id'],)).fetchone()
        db.close()
        self.assertIsNotNone(stamp[0])

        restored = conversations.unarchive(self.settings, self.agent['id'], [topic['id']])
        self.assertEqual(restored, {'unarchived': [topic['id']], 'skipped': []})
        self.assertIn(topic['id'], [row['id'] for row in self.listed(self.tg)])
        # Unarchive does not put the selection back on the topic.
        self.assertTrue(conversations.is_root(conversations.current(
            self.settings, 'telegram', self.tg.chat_id, self.tg.operator_id, self.agent['id'])))

    def test_root_is_rejected_and_direct_lookups_skip_an_archived_topic(self):
        topic = conversations.new(self.settings, self.web(), '预算')
        rows = self.listed(self.web())
        root = next(row for row in rows if conversations.is_root(row) and row['origin_channel'] == 'web')
        rejected = conversations.archive(self.settings, self.agent['id'], [root['id']])
        self.assertEqual(rejected, {'archived': [], 'skipped': [{'id': root['id'], 'reason': 'root'}]})
        self.assertIn(root['id'], [row['id'] for row in self.listed(self.web())])

        conversations.archive(self.settings, self.agent['id'], [topic['id']])
        self.assertIsNone(conversations.for_web_chat(self.settings, topic['transport_chat_id']))
        self.assertIsNone(conversations.current(
            self.settings, 'web', topic['transport_chat_id'], WEB_OPERATOR, self.agent['id']))
        topic_msg = InboundMessage(
            channel='web', operator_id=WEB_OPERATOR, chat_id=topic['transport_chat_id'],
            message_id=None, text='', chat_type='p2p')
        with self.assertRaises(PermissionError):
            conversations.execution_record(self.settings, topic_msg, topic['id'])

    def test_running_and_waiting_conversations_stay_in_the_list(self):
        topic = conversations.new(self.settings, self.web(), '正在做')
        JobQueue().configure(self.settings, runner=None, recover=False)
        path = Path(self.settings.codex_memory_root) / 'state' / 'job_queue.sqlite3'
        db = sqlite3.connect(path)
        db.execute(
            '''INSERT INTO queued_jobs
               (id, operator_id, channel, chat_id, mode, prompt, state, created_at, updated_at, position)
               VALUES (?,?,?,?,?,?,?,?,?,?)''',
            ('job-running', 'web-console', 'web', topic['transport_chat_id'], 'chat', 'work',
             'running', '2026-12-18T00:00:00+00:00', '2026-12-18T00:00:00+00:00', 1))
        db.commit()
        db.close()
        running = conversations.archive(self.settings, self.agent['id'], [topic['id']])
        self.assertEqual(running, {'archived': [], 'skipped': [{'id': topic['id'], 'reason': 'running'}]})
        self.assertIn(topic['id'], [row['id'] for row in self.listed(self.web())])

        db = sqlite3.connect(path)
        db.execute("UPDATE queued_jobs SET state='completed' WHERE id='job-running'")
        db.commit()
        db.close()
        create_pending('files.read', '', 'web-console', topic['transport_chat_id'], 'web')
        waiting = conversations.archive(self.settings, self.agent['id'], [topic['id']])
        self.assertEqual(waiting['skipped'], [{'id': topic['id'], 'reason': 'running'}])
        clear_all_pending()
        done = conversations.archive(self.settings, self.agent['id'], [topic['id']])
        self.assertEqual(done['archived'], [topic['id']])

    def test_archive_does_not_point_a_selection_at_a_missing_root(self):
        topic = conversations.new(self.settings, self.tg, '无根')
        root = next(row for row in self.listed(self.tg) if conversations.is_root(row) and row['origin_channel'] == 'telegram')
        path = Path(self.settings.codex_memory_root) / 'state' / 'job_queue.sqlite3'
        db = sqlite3.connect(path)
        db.execute('DELETE FROM agent_conversations WHERE id=?', (root['id'],))
        db.commit()
        db.close()
        result = conversations.archive(self.settings, self.agent['id'], [topic['id']])
        self.assertEqual(result['archived'], [topic['id']])
        db = sqlite3.connect(path)
        selected = db.execute(
            '''SELECT conversation_id FROM agent_conversation_selections
               WHERE channel=? AND chat_id=? AND operator=? AND agent_id=?''',
            ('telegram', self.tg.chat_id, self.tg.operator_id, self.agent['id'])).fetchone()
        db.close()
        self.assertEqual(selected[0], topic['id'])
        self.assertIsNone(conversations.current(
            self.settings, 'telegram', self.tg.chat_id, self.tg.operator_id, self.agent['id']))

    def test_a_row_from_another_operator_is_not_archived(self):
        topic = conversations.new(self.settings, self.tg, '别人的')
        path = Path(self.settings.codex_memory_root) / 'state' / 'job_queue.sqlite3'
        db = sqlite3.connect(path)
        db.execute('UPDATE agent_conversations SET origin_operator=? WHERE id=?', ('someone-else', topic['id']))
        db.commit()
        db.close()
        result = conversations.archive(self.settings, self.agent['id'], [topic['id']])
        self.assertEqual(result, {'archived': [], 'skipped': [{'id': topic['id'], 'reason': 'not_found'}]})
        db = sqlite3.connect(path)
        stamp = db.execute('SELECT archived_at FROM agent_conversations WHERE id=?', (topic['id'],)).fetchone()
        db.close()
        self.assertIsNone(stamp[0])

    def test_old_database_without_archived_at_migrates(self):
        path = (Path(self.settings.codex_memory_root) / 'state' / 'job_queue.sqlite3').resolve()
        cid = 'oldtopic0123456789abcdef0123456'
        db = sqlite3.connect(path)
        db.execute('DROP TABLE IF EXISTS agent_conversations')
        db.execute('DROP TABLE IF EXISTS agent_conversation_selections')
        db.execute(
            '''CREATE TABLE agent_conversations(
                 id TEXT PRIMARY KEY, agent_id TEXT NOT NULL,
                 origin_channel TEXT NOT NULL, origin_operator TEXT NOT NULL,
                 origin_chat_id TEXT NOT NULL, transport_chat_id TEXT NOT NULL UNIQUE,
                 history_key TEXT NOT NULL, title TEXT NOT NULL, created_at REAL NOT NULL)''')
        db.execute(
            'INSERT INTO agent_conversations VALUES (?,?,?,?,?,?,?,?,?)',
            (cid, self.agent['id'], 'telegram', '1', self.tg.chat_id,
             'topic-' + cid, 'agent:' + self.agent['id'] + ':conversation:' + cid, '旧话题', 1.0))
        db.commit()
        db.close()
        conversations._SCHEMA_READY.discard((path, path.stat().st_ino))
        self.assertIn(cid, [row['id'] for row in self.listed(self.tg)])
        db = sqlite3.connect(path)
        columns = {row[1] for row in db.execute('PRAGMA table_info(agent_conversations)')}
        db.close()
        self.assertIn('archived_at', columns)
        result = conversations.archive(self.settings, self.agent['id'], [cid])
        self.assertEqual(result['archived'], [cid])
        self.assertNotIn(cid, [row['id'] for row in self.listed(self.tg)])
