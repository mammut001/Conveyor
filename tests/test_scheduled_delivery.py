"""Briefings and reminders must actually reach the owner."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class BriefingDeliveryTest(unittest.TestCase):
    def test_telegram_briefing_uses_a_real_sender(self) -> None:
        from personal_tools.briefing import _send_briefing
        settings = SimpleNamespace(telegram_bot_token="t", telegram_allowed_user_id=42)
        with patch("scripts.telegram_api.send_message") as send:
            _send_briefing("telegram", "-100123:topic:7", "早安", settings)
            _send_briefing("feishu", "oc_1", "早安", settings)
        self.assertEqual(send.call_args_list[0].kwargs["chat_id"], -100123)
        self.assertIn("早安", send.call_args_list[1].args[1])
        self.assertNotIn("chat_id", send.call_args_list[1].kwargs)  # owner DM


class ReminderDeliveryTest(unittest.TestCase):
    def test_web_and_feishu_reminders_reach_the_owner_on_telegram(self) -> None:
        from scripts.scheduler_tick import _deliver_one
        settings = SimpleNamespace(telegram_bot_token="t", telegram_allowed_user_id=42)
        for channel in ("web", "feishu"):
            with self.subTest(channel=channel):
                reminder = SimpleNamespace(id=5, channel=channel, chat_id="x", text="交报告")
                with patch("scripts.telegram_api.send_message") as send:
                    ok, info = _deliver_one(settings, reminder, dry_run=False)
                self.assertTrue(ok, info)
                self.assertIn("交报告", send.call_args.args[1])

    def test_without_telegram_the_failure_is_reported(self) -> None:
        from scripts.scheduler_tick import _deliver_one
        settings = SimpleNamespace(telegram_bot_token="", telegram_allowed_user_id=None)
        ok, info = _deliver_one(settings, SimpleNamespace(id=1, channel="web", chat_id="x", text="t"), dry_run=False)
        self.assertFalse(ok)
        self.assertIn("web", info)


class BriefingRetryTest(unittest.TestCase):
    """A failed briefing is retried the same day, but only a few times."""

    def setUp(self) -> None:
        from personal_tools.store import PersonalToolsStore
        from tests.test_long_term_memory import _settings
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = _settings(Path(self.tmp.name))
        self.store = PersonalToolsStore(self.settings)
        self.op = "op-1"
        self.store.update_briefing_settings(
            self.op, enabled=True, local_time="09:00", channel="telegram", chat_id="42"
        )
        self.now = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
        self.date = "2026-06-15"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _send_fails(self):
        return patch("personal_tools.briefing._send_briefing", side_effect=RuntimeError("telegram down"))

    def _send_works(self):
        return patch("personal_tools.briefing._send_briefing")

    def test_failed_briefing_is_retried_the_same_day(self) -> None:
        from personal_tools.briefing import briefing_check_and_send
        with self._send_fails():
            self.assertEqual(briefing_check_and_send(self.settings, now_utc=self.now), 0)
        self.assertEqual(self.store.briefing_attempts_for_date(self.op, self.date), (False, 1))
        # A later tick the same day still tries, and then succeeds.
        with self._send_works():
            self.assertEqual(briefing_check_and_send(self.settings, now_utc=self.now), 1)
        self.assertEqual(self.store.briefing_attempts_for_date(self.op, self.date), (True, 0))

    def test_sent_day_is_not_retried(self) -> None:
        from personal_tools.briefing import briefing_check_and_send
        self.store.record_briefing_run(self.op, self.date, status="sent")
        with self._send_works() as send:
            self.assertEqual(briefing_check_and_send(self.settings, now_utc=self.now), 0)
        send.assert_not_called()

    def test_after_three_failures_no_more_attempts(self) -> None:
        from personal_tools.briefing import briefing_check_and_send
        for _ in range(3):
            with self._send_fails():
                self.assertEqual(briefing_check_and_send(self.settings, now_utc=self.now), 0)
        self.assertEqual(self.store.briefing_attempts_for_date(self.op, self.date), (False, 3))
        with self._send_works() as send:
            self.assertEqual(briefing_check_and_send(self.settings, now_utc=self.now), 0)
        send.assert_not_called()


class PastReminderTest(unittest.TestCase):
    def test_reminder_in_the_past_is_refused(self) -> None:
        from personal_tools.reminders import reminders_create
        from tests.test_long_term_memory import _settings
        with tempfile.TemporaryDirectory() as raw:
            settings = _settings(Path(raw))
            result = asyncio.run(reminders_create(settings, "提交报告 2020-01-01T09:00", operator_id="o"))
        self.assertFalse(result.ok)
        self.assertIn("已经过去", result.text)

class RoutineDstTest(unittest.TestCase):
    def test_fall_back_fires_a_fixed_time_job_once(self) -> None:
        from datetime import datetime, timezone
        from conveyor.automation.routines import next_fire
        first = next_fire("30 1 * * *", datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc), "America/Toronto")
        second = next_fire("30 1 * * *", first, "America/Toronto")
        self.assertEqual(first, datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc))
        self.assertEqual(second, datetime(2026, 11, 2, 6, 30, tzinfo=timezone.utc))

    def test_spring_forward_runs_a_job_in_the_missing_hour_after_the_jump(self) -> None:
        from datetime import datetime, timezone
        from conveyor.automation.routines import next_fire
        got = next_fire("30 2 * * *", datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc), "America/Toronto")
        self.assertEqual(got, datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc))  # 03:00 EDT, not the next day

    def test_hourly_jobs_keep_running_through_the_repeated_hour(self) -> None:
        from datetime import datetime, timezone
        from conveyor.automation.routines import next_fire
        t, fires = datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc), []
        for _ in range(3):
            t = next_fire("0 * * * *", t, "America/Toronto"); fires.append(t.hour)
        self.assertEqual(fires, [5, 6, 7])

    def test_spring_forward_saturday_late_does_not_skip_sunday(self) -> None:
        from conveyor.automation.routines import next_fire
        sat_late = datetime(2027, 3, 14, 4, 30, tzinfo=timezone.utc)  # 2027-03-13 23:30 EST
        expected = datetime(2027, 3, 14, 13, 0, tzinfo=timezone.utc)  # 2027-03-14 09:00 EDT
        self.assertEqual(next_fire("0 9 * * 0", sat_late, "America/Toronto"), expected)
        self.assertEqual(next_fire("0 9 14 * *", sat_late, "America/Toronto"), expected)

    def test_midnight_dst_transition_havana_and_beirut(self) -> None:
        from conveyor.automation.routines import next_fire
        # America/Havana springs forward 00:00 CST -> 01:00 CDT on 2026-03-08
        havana_sat = datetime(2026, 3, 8, 4, 30, tzinfo=timezone.utc)
        self.assertEqual(
            next_fire("0 9 * * 0", havana_sat, "America/Havana"),
            datetime(2026, 3, 8, 13, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            next_fire("30 0 * * *", havana_sat, "America/Havana"),
            datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc),
        )
        # Asia/Beirut springs forward 00:00 EET -> 01:00 EEST on 2027-03-28
        beirut_sat = datetime(2027, 3, 27, 21, 30, tzinfo=timezone.utc)
        self.assertEqual(
            next_fire("0 9 * * 0", beirut_sat, "Asia/Beirut"),
            datetime(2027, 3, 28, 6, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            next_fire("30 0 * * *", beirut_sat, "Asia/Beirut"),
            datetime(2027, 3, 27, 22, 0, tzinfo=timezone.utc),
        )

    def test_daily_job_matches_brute_force_over_one_year_in_toronto(self) -> None:
        from zoneinfo import ZoneInfo
        from conveyor.automation.routines import next_fire
        tz = ZoneInfo("America/Toronto")
        for day_offset in range(365):
            local_date = datetime(2026, 1, 1).date() + timedelta(days=day_offset)
            after_utc = datetime(
                local_date.year, local_date.month, local_date.day, 23, 30, tzinfo=tz
            ).astimezone(timezone.utc)
            curr = after_utc.replace(second=0, microsecond=0) + timedelta(minutes=1)
            while True:
                loc = curr.astimezone(tz)
                if loc.hour == 9 and loc.minute == 0 and loc.fold == 0:
                    brute_utc = curr
                    break
                curr += timedelta(minutes=1)
            got = next_fire("0 9 * * *", after_utc, "America/Toronto")
            self.assertEqual(
                got.astimezone(timezone.utc),
                brute_utc,
                f"mismatch for after={after_utc.isoformat()}",
            )

class TimezoneConfigTest(unittest.TestCase):
    def test_invalid_user_timezone_falls_back_to_utc_everywhere(self) -> None:
        import os
        from conveyor.core.config import load_settings
        with patch.dict(os.environ, {"USER_TIMEZONE": "Mars/Olympus"}):
            self.assertEqual(load_settings(".env.test.example").user_timezone, "UTC")
        with patch.dict(os.environ, {"USER_TIMEZONE": "Asia/Shanghai"}):
            self.assertEqual(load_settings(".env.test.example").user_timezone, "Asia/Shanghai")

class BriefingRemindersTest(unittest.TestCase):
    def test_reminders_due_later_today_are_listed(self) -> None:
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from personal_tools.briefing import _build_reminders_section
        from personal_tools.store import PersonalToolsStore
        from tests.test_long_term_memory import _settings
        with tempfile.TemporaryDirectory() as raw:
            settings = _settings(Path(raw))
            tz = ZoneInfo(settings.user_timezone)
            morning = datetime.now(tz).replace(hour=8, minute=0, second=0, microsecond=0)
            store = PersonalToolsStore(settings)
            store.create_reminder("o", "下午开会", morning + timedelta(hours=7))
            store.create_reminder("o", "明天交报告", morning + timedelta(days=1, hours=2))
            text = _build_reminders_section(settings, "o", morning)
        self.assertIn("下午开会", text)
        self.assertNotIn("明天交报告", text)

class ChineseReminderParseTest(unittest.TestCase):
    def test_common_chinese_time_phrases(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import personal_tools.reminder_parse as rp
        tz = ZoneInfo("Asia/Shanghai")
        fixed = datetime(2026, 11, 6, 14, 0, tzinfo=tz)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz) if tz else fixed

        cases = {
            "明天早上8点交报告": ("交报告", "11-07 08:00"),
            "下午3点半开会": ("开会", "11-06 15:30"),
            "今晚九点十五分 吃药": ("吃药", "11-06 21:15"),
            "10分钟后 取快递": ("取快递", "11-06 14:10"),
            "2小时后 回电话": ("回电话", "11-06 16:00"),
            "下午1点 午会": ("午会", "11-07 13:00"),  # already past today
            "后天 10:30 体检": ("体检", "11-08 10:30"),
        }
        with patch.object(rp, "datetime", FixedDatetime):
            for text, (body, when) in cases.items():
                with self.subTest(text=text):
                    got = rp.parse_reminder_text(text, tz_name="Asia/Shanghai")
                    self.assertIsNotNone(got)
                    self.assertEqual((got[0], got[1].astimezone(tz).strftime("%m-%d %H:%M")), (body, when))
            self.assertIsNone(rp.parse_reminder_text("普通的一句话", tz_name="Asia/Shanghai"))
            self.assertIsNone(rp.parse_reminder_text("3:30 meeting", tz_name="Asia/Shanghai"))


class ReminderRetryAndOrderingTest(unittest.TestCase):
    def setUp(self) -> None:
        from dataclasses import replace
        from personal_tools.store import PersonalToolsStore
        from tests.test_long_term_memory import _settings

        self.tmp = tempfile.TemporaryDirectory()
        self.settings = replace(
            _settings(Path(self.tmp.name)),
            telegram_bot_token="t",
            telegram_allowed_user_id=42,
            user_timezone="Asia/Shanghai",
        )
        self.store = PersonalToolsStore(self.settings)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_tick(self, send_mock, *, briefing_exc=None, patrol_fn=None):
        from scripts.scheduler_tick import run_tick

        briefing_patch = (
            patch("personal_tools.briefing.briefing_check_and_send", side_effect=briefing_exc)
            if briefing_exc is not None
            else patch("personal_tools.briefing.briefing_check_and_send", return_value=0)
        )
        patrol_patch = (
            patch("personal_tools.sentry.run_sentry_patrol", side_effect=patrol_fn)
            if patrol_fn is not None
            else patch("personal_tools.sentry.run_sentry_patrol", return_value=([], None))
        )
        with (
            patch("scripts.scheduler_tick.load_settings", return_value=self.settings),
            patch("scripts.telegram_api.send_message", send_mock),
            briefing_patch,
            patch("personal_tools.topic_watch.check_topic_watches_and_send", return_value=0),
            patrol_patch,
        ):
            return run_tick()

    def test_five_urlerror_ticks_then_success_delivers_once(self) -> None:
        import urllib.error
        from unittest.mock import MagicMock

        due = datetime.now(timezone.utc) - timedelta(minutes=2)
        row = self.store.create_reminder("op", "吃药", due, channel="telegram", chat_id="42")

        send_fail = MagicMock(side_effect=urllib.error.URLError("network down"))
        for _ in range(5):
            self.assertEqual(self._run_tick(send_fail), (0, 1))
            saved = self.store.get_reminder(row.id)
            self.assertEqual(saved.status, "pending")
            self.assertEqual(saved.delivery_status, "failed")
            self.assertEqual(saved.retry_count, 0)

        send_ok = MagicMock()
        self.assertEqual(self._run_tick(send_ok), (1, 0))
        self.assertEqual(send_ok.call_count, 1)
        self.assertNotIn("网络恢复后补发", send_ok.call_args.args[1])
        saved = self.store.get_reminder(row.id)
        self.assertEqual(saved.status, "done")
        self.assertEqual(saved.delivery_status, "delivered")

        self.assertEqual(self._run_tick(send_ok), (0, 0))
        self.assertEqual(send_ok.call_count, 1)

    def test_plain_oserror_is_transient(self) -> None:
        from unittest.mock import MagicMock

        due = datetime.now(timezone.utc) - timedelta(minutes=1)
        row = self.store.create_reminder("op", "喝水", due, channel="telegram", chat_id="42")

        send_fail = MagicMock(side_effect=OSError("Network is unreachable"))
        for _ in range(3):
            self.assertEqual(self._run_tick(send_fail), (0, 1))
        saved = self.store.get_reminder(row.id)
        self.assertEqual(saved.retry_count, 0)
        self.assertEqual(saved.status, "pending")

        send_ok = MagicMock()
        self.assertEqual(self._run_tick(send_ok), (1, 0))
        self.assertEqual(self.store.get_reminder(row.id).status, "done")

    def test_http_400_stops_after_three_attempts(self) -> None:
        import urllib.error
        from unittest.mock import MagicMock

        due = datetime.now(timezone.utc) - timedelta(minutes=2)
        row = self.store.create_reminder("op", "坏消息", due, channel="telegram", chat_id="42")
        bad_req = urllib.error.HTTPError("https://api.telegram.org", 400, "Bad Request", None, None)
        send_fail = MagicMock(side_effect=bad_req)

        for expected_retry in (1, 2, 3):
            self.assertEqual(self._run_tick(send_fail), (0, 1))
            saved = self.store.get_reminder(row.id)
            self.assertEqual(saved.retry_count, expected_retry)
            self.assertEqual(saved.status, "pending")
            self.assertEqual(saved.delivery_status, "failed")

        send_ok = MagicMock()
        self.assertEqual(self._run_tick(send_ok), (0, 0))
        send_ok.assert_not_called()

    def test_transient_failure_over_24h_late_stops_retries(self) -> None:
        import urllib.error
        from unittest.mock import MagicMock

        due = datetime.now(timezone.utc) - timedelta(hours=25)
        row = self.store.create_reminder("op", "过期提醒", due, channel="telegram", chat_id="42")
        send_fail = MagicMock(side_effect=urllib.error.URLError("still down"))

        with self.assertLogs("scheduler_tick", level="ERROR") as logs:
            self.assertEqual(self._run_tick(send_fail), (0, 1))
        self.assertTrue(any("24h" in msg for msg in logs.output))
        saved = self.store.get_reminder(row.id)
        self.assertEqual(saved.retry_count, 3)
        self.assertEqual(saved.delivery_status, "failed")

        send_ok = MagicMock()
        self.assertEqual(self._run_tick(send_ok), (0, 0))
        send_ok.assert_not_called()

    def test_late_reminder_appends_original_time_in_user_timezone(self) -> None:
        from unittest.mock import MagicMock
        from zoneinfo import ZoneInfo

        due = (datetime.now(timezone.utc) - timedelta(minutes=15)).replace(microsecond=0)
        self.store.create_reminder("op", "交报告", due, channel="telegram", chat_id="42")
        expected_local = due.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")

        send_ok = MagicMock()
        self.assertEqual(self._run_tick(send_ok), (1, 0))
        self.assertIn(f"（原定 {expected_local}，网络恢复后补发）", send_ok.call_args.args[1])

    def test_reminder_cancelled_between_listing_and_sending_is_skipped(self) -> None:
        from unittest.mock import MagicMock
        from personal_tools.store import PersonalToolsStore

        due = datetime.now(timezone.utc) - timedelta(minutes=1)
        row = self.store.create_reminder("op", "已取消", due, channel="telegram", chat_id="42")
        orig_list = PersonalToolsStore.list_due_deliverable_reminders

        def list_then_cancel(store_self, **kwargs):
            rows = orig_list(store_self, **kwargs)
            store_self.cancel_reminder("op", row.id)
            return rows

        send_ok = MagicMock()
        with patch.object(PersonalToolsStore, "list_due_deliverable_reminders", list_then_cancel):
            self.assertEqual(self._run_tick(send_ok), (0, 0))
        send_ok.assert_not_called()
        self.assertEqual(self.store.get_reminder(row.id).status, "cancelled")

    def test_reminders_are_sent_before_patrol_runs(self) -> None:
        due = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.store.create_reminder("op", "吃药", due, channel="telegram", chat_id="42")
        order: list[str] = []

        def fake_send(*args, **kwargs):
            order.append("send_reminder")

        def fake_patrol(*args, **kwargs):
            order.append("sentry_patrol")
            return [], None

        self.assertEqual(self._run_tick(fake_send, patrol_fn=fake_patrol), (1, 0))
        self.assertEqual(order, ["send_reminder", "sentry_patrol"])

    def test_briefing_exception_does_not_affect_reminders(self) -> None:
        from unittest.mock import MagicMock

        due = datetime.now(timezone.utc) - timedelta(minutes=1)
        row = self.store.create_reminder("op", "吃药", due, channel="telegram", chat_id="42")
        send_ok = MagicMock()
        self.assertEqual(self._run_tick(send_ok, briefing_exc=RuntimeError("boom")), (1, 0))
        self.assertEqual(send_ok.call_count, 1)
        self.assertEqual(self.store.get_reminder(row.id).status, "done")

    def test_transient_send_error_alias(self) -> None:
        from personal_tools import sentry

        self.assertIs(sentry._is_transient_send_error, sentry.is_transient_send_error)


if __name__ == "__main__":
    unittest.main()
