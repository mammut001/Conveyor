"""Reminder replies show times in the owner's timezone, not raw UTC ISO strings."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from personal_tools import reminders
from personal_tools.reminders import _format_due


class FormatDueTests(unittest.TestCase):
    NOW = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)

    def test_local_time_weekday_and_no_year_this_year(self) -> None:
        self.assertEqual(_format_due("2026-11-23T15:00:00+00:00", "America/Toronto", now=self.NOW), "11月23日 周一 10:00")

    def test_other_year_is_shown_and_z_suffix_parses(self) -> None:
        self.assertEqual(_format_due("2027-01-01T14:00:00Z", "America/Toronto", now=self.NOW), "2027年1月1日 周五 09:00")

    def test_unknown_timezone_falls_back_to_utc_and_garbage_passes_through(self) -> None:
        self.assertEqual(_format_due("2026-11-23T15:00:00+00:00", "Not/AZone", now=self.NOW), "11月23日 周一 15:00")
        self.assertEqual(_format_due("not a date", "America/Toronto", now=self.NOW), "not a date")


class ReminderRepliesTests(unittest.TestCase):
    def test_create_and_list_show_local_times(self) -> None:
        from tests.test_web_reminders_api import _settings

        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(_settings(Path(tmp)), user_timezone="America/Toronto")
            created = asyncio.run(reminders.reminders_create(settings, "2027年1月1日上午9点 测试", operator_id="42"))
            self.assertTrue(created.ok, created.text)
            self.assertIn("2027年1月1日 周五 09:00", created.text)
            self.assertNotIn("+00:00", created.text)
            listed = asyncio.run(reminders.reminders_list(settings, "", operator_id="42"))
            self.assertIn("2027年1月1日 周五 09:00 · 测试", listed.text)
            self.assertNotIn("T14:00", listed.text)

    def test_list_says_in_words_what_is_still_active(self) -> None:
        from personal_tools.store import PersonalToolsStore
        from tests.test_web_reminders_api import _settings

        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(_settings(Path(tmp)), user_timezone="UTC")
            store = PersonalToolsStore(settings)
            due = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
            cancelled = store.create_reminder("42", "交水费", due)
            store.cancel_reminder("42", cancelled.id)
            done = store.create_reminder("42", "喝水", due)
            store.mark_reminder_done(done.id, due.isoformat())

            listed = asyncio.run(reminders.reminders_list(settings, "", operator_id="42")).text
            self.assertTrue(listed.startswith("现在没有待提醒的提醒。"), listed)
            self.assertIn("已结束，不会再提醒 (2):", listed)
            self.assertIn(f"❌ 已取消 #{cancelled.id} ", listed)
            self.assertIn(f"✅ 已提醒 #{done.id} ", listed)

            waiting = store.create_reminder("42", "开会", due)
            listed = asyncio.run(reminders.reminders_list(settings, "", operator_id="42")).text
            active, ended = listed.split("已结束，不会再提醒 (2):")
            self.assertTrue(active.startswith("待提醒 (1):"), listed)
            self.assertIn(f"⏳ 待提醒 #{waiting.id} ", active)
            self.assertNotIn("交水费", active)
            self.assertNotIn("开会", ended)

    def test_unfiltered_list_shows_pending_then_recent_finished(self) -> None:
        from datetime import timedelta

        from personal_tools.projects import _collect_facts
        from personal_tools.store import PersonalToolsStore
        from tests.test_web_reminders_api import _settings

        with tempfile.TemporaryDirectory() as tmp:
            settings = replace(_settings(Path(tmp)), user_timezone="UTC")
            store = PersonalToolsStore(settings)
            owner = "42"
            old = datetime(2020, 1, 1, tzinfo=timezone.utc)
            for i in range(20):
                row = store.create_reminder(owner, f"旧完成{i:02d}", old + timedelta(days=i))
                store.mark_reminder_done(row.id, (old + timedelta(days=i)).isoformat())
            cancelled = store.create_reminder(owner, "较新取消", datetime(2021, 1, 1, tzinfo=timezone.utc))
            store.cancel_reminder(owner, cancelled.id)
            store.create_reminder("999", "别人的提醒", datetime(2026, 1, 1, tzinfo=timezone.utc))
            store.create_reminder(owner, "稍后开会", datetime(2026, 12, 15, 9, tzinfo=timezone.utc))
            store.create_reminder(owner, "即将开会", datetime(2026, 12, 1, 9, tzinfo=timezone.utc))

            listed = asyncio.run(reminders.reminders_list(settings, "3", operator_id=owner))
            self.assertTrue(listed.ok, listed.text)
            body = [line for line in listed.text.splitlines() if line.startswith(("⏳", "✅", "❌"))]
            self.assertEqual(len(body), 3)
            self.assertIn("即将开会", body[0])
            self.assertIn("稍后开会", body[1])
            self.assertIn("较新取消", body[2])
            self.assertNotIn("旧完成00", listed.text)
            self.assertNotIn("别人的提醒", listed.text)

            pending_only = store.list_reminders(owner, limit=5, status="pending")
            self.assertEqual([r.text for r in pending_only], ["即将开会", "稍后开会"])

            project = store.create_project_profile(owner, "示例")
            facts = _collect_facts(settings, project, owner)
            self.assertIn("即将开会", facts)
            self.assertIn("稍后开会", facts)
            self.assertLess(facts.index("即将开会"), facts.index("稍后开会"))
            self.assertNotIn("较新取消", facts)
            self.assertNotIn("旧完成", facts)

            for row in pending_only:
                self.assertTrue(store.cancel_reminder(owner, row.id))
            empty = _collect_facts(settings, project, owner)
            self.assertIn("[提醒] 无待办提醒", empty)
            self.assertNotIn("较新取消", empty)
            self.assertNotIn("旧完成", empty)


if __name__ == "__main__":
    unittest.main()
